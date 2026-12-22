"""Whole-project grain inference over a dbt manifest.

Models are analysed in dependency order.  For each model we keep two relation
types:

``inferred``  what the model's own SQL proves, given what is known upstream
``known``     ``inferred`` plus the facts asserted by the model's own tests

A uniqueness test is *redundant* when ``inferred`` already proves it: the
proof only uses the model's SQL and facts established upstream, never the test
itself, so removing every redundant test leaves all remaining guarantees
intact (induction over the DAG).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from grainlint.analyzer import BRANCH, Analysis, Analyzer, JoinInfo, Options
from grainlint.conventions import Conventions, load_conventions
from grainlint.diagnostics import nullable_key
from grainlint.intent import Declared, breaks_grain, judge_fanouts
from grainlint.props import ALL, FD, Cond, Key, Props
from grainlint.relation import Catalog, RelType, format_key, format_keys, norm

from .manifest import Manifest, Node, TestFact, documented_keys, load_manifest
from .render import Relation, Renderer, RenderError

MERGE_STRATEGIES = {None, "", "merge", "delete+insert", "default"}
WARN_ONLY = "warn-only test: its result is not relied on downstream"
#: verdicts of a declared key that are reported
DECLARED_ISSUES = ("narrower", "coarser", "unproven", "nullable")


@dataclass
class TestResult:
    test: TestFact
    #: proven | implied | declared | unproven | conditional
    #:   proven    the model's SQL and upstream facts already guarantee it: the test can be skipped
    #:   implied   follows from the model's other tests
    #:   declared  only restates the model's own (unverified) incremental unique_key, or follows from a
    #:             documented grain that is trusted but not checked: keep the test
    verdict: str
    strength: str | None = None  # strict | lax (what was proven)
    basis: list[str] = field(default_factory=list)
    #: a strictly smaller column set that is already provably unique
    narrower: tuple[str, ...] | None = None
    note: str = ""
    #: conservative mode only: does the proof also hold when upstream *tables* are known only by
    #: the tests that run on them, not by the grain inferred from their SQL?  (None: mode off)
    independent: bool | None = None

    @property
    def assumptions(self) -> list[str]:
        """What the proof takes on trust: expression assumptions and unverified upstream declarations."""
        return [b for b in self.basis if b.startswith(("assume:", "config:", "convention:", "meta:"))]

    def to_dict(self) -> dict[str, Any]:
        return {
            "test": self.test.unique_id, "name": self.test.name, "kind": self.test.kind,
            "columns": list(self.test.columns), "verdict": self.verdict, "strength": self.strength,
            "basis": self.basis, "narrower": list(self.narrower) if self.narrower else None, "note": self.note,
            "origin": self.test.origin, "independent": self.independent,
        }  # fmt: skip


@dataclass
class DeclaredResult:
    """A grain declared in config (``unique_key``, constraint, ``meta``) checked against inference."""

    source: str  # unique_key | constraint | meta
    columns: tuple[str, ...]
    #: proven | narrower | coarser | unproven | nullable | unknown
    verdict: str
    detail: str = ""
    tested: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "columns": list(self.columns), "verdict": self.verdict, "detail": self.detail,
                "tested": self.tested}  # fmt: skip


@dataclass
class ModelResult:
    node: Node
    status: str = "ok"  # ok | source | seed | no-sql | render-error | parse-error | error
    error: str | None = None
    sql: str | None = None
    sql_origin: str | None = None  # compiled | rendered
    analysis: Analysis | None = None
    inferred: RelType = field(default_factory=RelType.unknown)
    known: RelType = field(default_factory=RelType.unknown)
    tests: list[TestResult] = field(default_factory=list)
    declared: list[DeclaredResult] = field(default_factory=list)
    #: keys the SELECT proves per run but which do not carry over to the stored table
    per_run_only: bool = False
    notes: list[str] = field(default_factory=list)
    #: why documented grains were not taken as facts (``trust_documented_grain`` only); also in ``notes``
    unused_grains: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.node.name

    @property
    def joins(self) -> list[JoinInfo]:
        return self.analysis.joins if self.analysis else []

    @property
    def grain(self) -> str:
        return self.known.describe()

    @property
    def grain_origin(self) -> str:
        """inferred | tested | declared | unknown: where the model's grain comes from."""
        if self.inferred.keys:
            return "inferred"
        if self.known.keys:
            if any(
                any(b.startswith(("config:", "constraint:", "meta:")) for b in k.basis) for k in self.known.keys
            ) and not any(any(b.startswith("test:") for b in k.basis) for k in self.known.keys):
                return "declared"
            return "tested"
        return "unknown"

    def to_dict(self, with_sql: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.node.unique_id, "name": self.node.name, "resource_type": self.node.resource_type,
            "materialized": self.node.materialized, "path": self.node.path, "status": self.status, "error": self.error,
            "grain": self.grain, "grain_origin": self.grain_origin, "inferred": self.inferred.describe(),
            "keys": self.known.to_dict()["keys"], "columns": list(self.known.columns),
            "depends_on": list(self.node.depends_on),
            "tests": [t.to_dict() for t in self.tests], "declared": [d.to_dict() for d in self.declared],
            "joins": [j.to_dict() for j in self.joins], "per_run_only": self.per_run_only, "notes": self.notes,
        }  # fmt: skip
        if with_sql:
            d["sql"] = self.sql
            d["selects"] = [s.to_dict() for s in self.analysis.selects] if self.analysis else []
        return d


@dataclass
class ProjectAnalysis:
    manifest: Manifest
    results: dict[str, ModelResult] = field(default_factory=dict)
    seconds: float = 0.0
    #: names of the convention packs whose assumptions were used
    conventions: list[str] = field(default_factory=list)
    #: redundant tests are only those proven from upstream tests alone (see ``analyze_manifest``)
    conservative: bool = False

    # ----------------------------------------------------------------- views
    def models(self) -> list[ModelResult]:
        return [r for r in self.results.values() if r.node.resource_type in ("model", "snapshot")]

    def by_name(self, name: str) -> ModelResult | None:
        for r in self.results.values():
            if r.node.name == name:
                return r
        return None

    def redundant_tests(self, include_assumed: bool = True) -> list[tuple[ModelResult, TestResult]]:
        out = []
        for r in self.models():
            for t in r.tests:
                if t.test.kind == "unique" and t.verdict == "proven" and (include_assumed or not t.assumptions):
                    if self.conservative and not t.independent:
                        continue
                    out.append((r, t))
        return out

    def fanout_joins(self) -> list[tuple[ModelResult, JoinInfo]]:
        return [(r, j) for r in self.models() for j in r.joins if j.fans_out]

    def unknown_joins(self) -> list[tuple[ModelResult, JoinInfo]]:
        return [(r, j) for r in self.models() for j in r.joins if j.cardinality == "unknown"]

    def double_counts(self) -> list[tuple[ModelResult, Any]]:
        return [(r, i) for r in self.models() if r.analysis for i in r.analysis.issues if i.code == "fanout-aggregate"]

    def catalog(self, bare_names: bool = True) -> Catalog:
        """The grain of every node as a catalog: relation names, plus bare model names when unambiguous."""
        cat = Catalog()
        seen: dict[str, int] = {}
        for r in self.results.values():
            seen[norm(r.node.alias or r.node.name)] = seen.get(norm(r.node.alias or r.node.name), 0) + 1
        for r in self.results.values():
            cat.add(r.node.catalog_name, r.known, label=r.node.name)
            bare = norm(r.node.alias or r.node.name)
            if bare_names and seen[bare] == 1 and bare not in cat.names():
                cat.add(bare, r.known, label=r.node.name)
        return cat

    def declared_issues(self) -> list[tuple[ModelResult, DeclaredResult]]:
        return [(r, d) for r in self.models() for d in r.declared
                if d.verdict in DECLARED_ISSUES]  # fmt: skip

    def summary(self) -> dict[str, Any]:
        ms = self.models()
        ok = [r for r in ms if r.status == "ok"]
        tests = [t for r in ms for t in r.tests if t.test.kind == "unique"]
        joins = [j for r in ms for j in r.joins]
        cards: dict[str, int] = {}
        for j in joins:
            cards[j.cardinality] = cards.get(j.cardinality, 0) + 1
        status: dict[str, int] = {}
        for r in ms:
            status[r.status] = status.get(r.status, 0) + 1
        origin: dict[str, int] = {}
        for r in ms:
            origin[r.grain_origin] = origin.get(r.grain_origin, 0) + 1
        return {
            "models": len(ms), "analysed": len(ok), "status": status, "grain_origin": origin,
            "grain_inferred": sum(1 for r in ok if r.inferred.keys),
            "grain_known": sum(1 for r in ms if r.known.keys),
            "unique_tests": len(tests),
            "unique_tests_proven": sum(1 for t in tests if t.verdict == "proven"),
            "unique_tests_proven_without_assumptions": sum(1 for t in tests if t.verdict == "proven" and not t.assumptions),
            "unique_tests_proven_from_tests_alone": (sum(1 for t in tests if t.verdict == "proven" and t.independent)
                                                     if self.conservative else None),
            "unique_tests_implied_by_sibling": sum(1 for t in tests if t.verdict == "implied"),
            "unique_tests_restating_unique_key": sum(1 for t in tests if t.verdict == "declared"),
            "unique_tests_wider_than_needed": sum(1 for t in tests if t.narrower),
            "joins": len(joins), "join_cardinality": cards,
            "fanouts_matching_declared_grain": sum(1 for j in joins if j.intent == "matches"),
            "fanouts_breaking_declared_grain": sum(1 for j in joins if j.intent == "breaks"),
            "declared_checked": sum(len(r.declared) for r in ms),
            "declared_issues": len(self.declared_issues()),
            # disabled tests count as facts only with use_disabled_tests; otherwise their grains are missing
            "unique_tests_disabled": 0 if self.manifest.use_disabled_tests else len(self.manifest.disabled_tests),
            "seconds": round(self.seconds, 2),
        }  # fmt: skip

    def to_dict(self, with_sql: bool = False) -> dict[str, Any]:
        return {
            "project": self.manifest.project_name, "adapter": self.manifest.adapter_type, "summary": self.summary(),
            "conventions": list(self.conventions),
            "nodes": [r.to_dict(with_sql) for r in self.results.values()],
        }  # fmt: skip


# --------------------------------------------------------------------------- analysis


def analyze_manifest(manifest: Manifest | str | Mapping[str, Any], *, options: Options | None = None,
                     project_dir: str | None = None, vars: Mapping[str, Any] | None = None,
                     select: Iterable[str] | None = None, trust_unique_key: bool = True,
                     trust_constraints: bool = False, env_vars: Mapping[str, str] | None = None,
                     progress: Callable[[int, int], None] | None = None,
                     use_disabled_tests: bool = False, assume_relations_exist: bool = False,
                     conventions: Iterable[Any] | Conventions | None = None,
                     conservative_tests: bool = False, trust_documented_grain: bool = False) -> ProjectAnalysis:  # fmt: skip
    """Infer grain for every model of a dbt project.

    ``trust_unique_key``  treat an incremental model's ``unique_key`` as a key of the
                          stored table even when the batch query is not provably unique on it
    ``trust_constraints`` treat (usually unenforced) ``primary_key`` / ``unique`` model
                          constraints as facts rather than as claims to verify
    ``trust_documented_grain``  treat ``meta.grain``, ``meta.primary_key`` and ``meta.unique_key`` that name
                          columns as keys of the model, source or seed for everything downstream. They are
                          still checked against the inferred grain, and a unique test that is unproven
                          without them is ``declared``, not redundant: nothing else checks the claim.
                          Analyses the project twice, to tell those tests apart
    ``conventions``       convention packs (built-in names, files or mappings) whose keys and
                          dependencies are assumed for the sources they match; the project can
                          also name them in ``vars: {grainlint: {conventions: [...]}}``.
                          Ignored with ``Options.strict()``
    ``conservative_tests``  a unique test counts as redundant only if its proof rests on the model's
                          own SQL and on upstream *tests*, not on the grain inferred from the SQL of
                          an upstream table: a table can hold rows its SQL never produced (manual
                          inserts, backfills), which a test that still runs would catch
    ``assume_relations_exist``  when rendering offline, answer ``adapter.get_relation`` with "the
                          relation exists" instead of reporting the model as ``needs-database``
    """
    if not isinstance(manifest, Manifest):
        manifest = load_manifest(manifest, project_dir, use_disabled_tests)
    t0 = time.time()
    pa = ProjectAnalysis(manifest)
    ctx = _Context(manifest, options, vars, env_vars, trust_unique_key, trust_constraints, assume_relations_exist,
                   trust_documented_grain)  # fmt: skip
    if not isinstance(conventions, Conventions):
        named = list(conventions or [])
        declared = ctx.vars.get("grainlint")
        if not named and isinstance(declared, Mapping):
            named = list(declared.get("conventions") or [])
        conventions = load_conventions(named)
    if "convention" in ctx.options.assume:
        ctx.conventions = conventions
        ctx.catalog.conventions = conventions
    pa.conventions = ctx.conventions.names
    pa.conservative = ctx.conservative = conservative_tests
    ctx.tested.conventions = ctx.catalog.conventions
    wanted = set(select) if select else None
    order = manifest.order()
    for uid, n in manifest.nodes.items():
        if n.resource_type == "source":
            pa.results[uid] = ctx.source(n)
    for i, node in enumerate(order):
        res = ctx.model(node)
        pa.results[node.unique_id] = res
        if progress:
            progress(i + 1, len(order))
    if trust_documented_grain:
        base = analyze_manifest(manifest, options=options, vars=vars, trust_unique_key=trust_unique_key,
                                trust_constraints=trust_constraints, env_vars=env_vars,
                                assume_relations_exist=assume_relations_exist, conventions=conventions,
                                conservative_tests=conservative_tests)  # fmt: skip
        _judge_without_documentation(pa, base)
    if wanted:
        pa.results = {u: r for u, r in pa.results.items() if r.node.name in wanted or u in wanted}
    pa.seconds = time.time() - t0
    return pa


class _Context:
    def __init__(self, manifest: Manifest, options: Options | None, vars: Mapping[str, Any] | None,
                 env_vars: Mapping[str, str] | None, trust_unique_key: bool, trust_constraints: bool,
                 assume_relations_exist: bool = False, trust_documented_grain: bool = False):  # fmt: skip
        self.m = manifest
        self.options = options or Options()
        self.catalog = Catalog()
        self.trust_unique_key = trust_unique_key
        self.trust_constraints = trust_constraints
        self.trust_documented_grain = trust_documented_grain
        self.assume_relations_exist = assume_relations_exist
        self.conventions = Conventions()
        self.conservative = False
        #: conservative mode: what each relation is known to be without trusting the SQL of stored tables
        self.tested = Catalog()
        self.current: Node | None = None
        self._renderer: Renderer | None = None
        self.vars = {**manifest.vars, **dict(vars or {})}
        self._env_vars = env_vars
        self._columns_by_relation: dict[str, list[str]] | None = None

    # ---------------------------------------------------------------- render
    @property
    def renderer(self) -> Renderer:
        if self._renderer is None:
            self._renderer = Renderer(
                self.m.macros, adapter_type=self.m.adapter_type, project_name=self.m.project_name, vars=self.vars,
                resolve_ref=self._ref, resolve_source=self._source, env_vars=self._env_vars, graph=self.m.raw,
                columns_for=self._columns_for, relations_exist=self.assume_relations_exist,
            )  # fmt: skip
        return self._renderer

    def _columns_for(self, relation: Any) -> list[str]:
        """Documented columns of a relation, standing in for ``adapter.get_columns_in_relation``."""
        if self._columns_by_relation is None:
            self._columns_by_relation = {}
            for n in self.m.nodes.values():
                if n.columns:
                    self._columns_by_relation[".".join(norm(p) for p in n.catalog_name.split("."))] = list(n.columns)
                    if n.alias or n.name:
                        self._columns_by_relation.setdefault(norm(n.alias or n.name), list(n.columns))
        rel = ".".join(norm(p) for p in str(relation).split("."))
        return self._columns_by_relation.get(rel) or self._columns_by_relation.get(rel.split(".")[-1]) or []

    def _relation(self, n: Node) -> Relation:
        return Relation(n.database, n.schema, n.alias or n.name, n.catalog_name)

    def _ref(self, *args: Any, **kwargs: Any) -> Relation:
        n = self.m.resolve_ref(self.current, *args, **kwargs)
        if n is None:
            name = [a for a in args if isinstance(a, str)]
            return Relation(None, None, name[-1] if name else "unknown_ref")
        return self._relation(n)

    def _source(self, *args: Any) -> Relation:
        if len(args) >= 2:
            n = self.m.resolve_source(args[0], args[1])
            if n is not None:
                return self._relation(n)
            return Relation(None, str(args[0]), str(args[1]))
        return Relation(None, None, str(args[0]) if args else "unknown_source")

    def _sql(self, node: Node, incremental: bool = False) -> tuple[str, str]:
        if node.compiled_code and not incremental:
            return node.compiled_code, "compiled"
        if node.raw_code is None:
            raise RenderError("no SQL in manifest")
        self.current = node
        try:
            sql = self.renderer.render(node.raw_code, this=self._relation(node), config=node.config,
                                       model={"name": node.name, "unique_id": node.unique_id, "alias": node.alias,
                                              "config": node.config, "path": node.path, "tags": node.tags},
                                       incremental=incremental, package=node.package_name)  # fmt: skip
        finally:
            self.current = None
        return sql, "rendered"

    # ----------------------------------------------------------------- facts
    def _facts(self, node: Node) -> list[TestFact]:
        facts = list(node.tests)
        if self.trust_constraints:
            facts += self.m.constraints.get(node.unique_id, [])
        return facts

    def _documented(self, node: Node, rel: RelType, res: ModelResult) -> list[TestFact]:
        """The documented grains to take as facts: those that ``rel`` (tests applied) does not already have."""
        if not self.trust_documented_grain:
            return []
        out = []
        known = {*rel.columns, *node.columns} if rel.open else set(rel.columns)
        for f in documented_keys(node):
            if rel.key_status(f.columns) is not None:
                continue
            missing = [c for c in f.columns if c not in known]
            # a bare word may be prose (`grain: customer`): it needs a column of that name
            prose = f.name == "meta.grain" and isinstance(node.meta["grain"], str)
            if missing and (prose or not rel.open):
                why = f"no column {', '.join(missing)} is known"
            elif node.resource_type == "snapshot" and not {"dbt_valid_from", "dbt_scd_id"} & set(f.columns):
                # the table keeps every version of a row; its unique_key already gives the grain of the current ones
                why = "a snapshot repeats it once per version"
            elif (
                res.status == "ok"
                and res.analysis is not None
                and breaks_grain(res.analysis, Declared(f.columns), res.inferred)
            ):
                why = "a fan-out join in the model can repeat it; a unique test makes it a fact"
            else:
                out.append(f)
                continue
            res.unused_grains.append(f"{f.name} ({', '.join(f.columns)}) not used: {why}")
        res.notes += res.unused_grains
        return out

    def _apply_facts(
        self, rel: RelType, node: Node, facts: Iterable[TestFact], skip: TestFact | None = None
    ) -> RelType:
        keys: list[Key] = []
        nn: set[str] = set()
        for f in facts:
            if f is skip or f.where or not f.enforced:
                continue  # a filtered or warn-only test does not establish a fact
            if f.kind == "not_null":
                nn |= set(f.columns)
            elif f.kind == "unique":
                keys.append(
                    Key(frozenset(f.columns), f.strict, frozenset([f"{f.origin}:{node.name}({', '.join(f.columns)})"]))
                )
        props = rel.props
        if nn:
            props = props.with_notnull(nn)
        if keys:
            props = props.with_keys(keys)
            props = props.with_notnull(())  # re-evaluate strictness against NOT NULL facts
            props = replace(props, keys=tuple(_strictify(props.keys, props.notnull)))
        cols = rel.columns
        if rel.open and node.columns:
            cols = tuple(dict.fromkeys(list(rel.columns) + node.columns))
        return RelType(cols, rel.open, props)

    # --------------------------------------------------------------- sources
    def source(self, node: Node) -> ModelResult:
        res = ModelResult(node, status="source")
        base = RelType(tuple(node.columns), True, Props())
        if self.conventions:
            base = self.conventions.apply(base, self._names(node), source=True)
        tested = self._apply_facts(base, node, self._facts(node))
        res.known = self._apply_facts(tested, node, self._documented(node, tested, res))
        self._register(node, res.known)
        self.tested.add(node.catalog_name, res.known, label=node.unique_id)
        return res

    @staticmethod
    def _names(node: Node) -> list[str]:
        """The ``schema.table`` spellings a convention rule can match: as declared and as stored."""
        out = []
        if node.resource_type == "source":
            out.append(f"{node.config.get('source_name')}.{node.config.get('table_name')}")
        out.append(f"{node.schema}.{node.alias or node.name}")
        return [n for n in out if "None" not in n]

    def _register(self, node: Node, rel: RelType) -> None:
        self.catalog.add(node.catalog_name, rel, label=node.unique_id)

    # ---------------------------------------------------------------- models
    def model(self, node: Node) -> ModelResult:
        res = ModelResult(node)
        if node.resource_type == "seed":
            res.status = "seed"
            base = RelType(tuple(node.columns), True, Props())
        elif node.language != "sql":
            res.status = "no-sql"
            res.error = f"{node.language} model"
            base = RelType(tuple(node.columns), True, Props())
        else:
            base = self._infer(node, res)
        res.inferred = base
        stored = self._stored(node, res, base)
        facts = self._facts(node)
        tested = self._apply_facts(stored, node, facts)
        res.known = self._apply_facts(tested, node, self._documented(node, tested, res))
        if node.resource_type in ("model", "snapshot"):
            self._judge_tests(node, res, stored, facts)
            if res.analysis is not None and res.status == "ok":
                # before the declared keys are judged: a fan-out that matches one is no reason to doubt another
                judge_fanouts(res.analysis, self.declared_grains(node), base)
            self._judge_declared(node, res, base)
        self._register(node, res.known)
        if self.conservative:
            self._conservative(node, res, facts)
        return res

    def _conservative(self, node: Node, res: ModelResult, facts: list[TestFact]) -> None:
        """Re-derive the model against upstream relations known only by tests (and by the SQL of views).

        A view or ephemeral model is its SQL.  A table, an incremental model or a snapshot is
        whatever rows are in it: its SQL says what dbt writes, a test says what is there.
        """
        full, self.catalog = self.catalog, self.tested
        trust, self.trust_unique_key = self.trust_unique_key, False  # a unique_key is a claim here, not a fact
        try:
            again = ModelResult(node)
            base = self._infer(node, again) if node.resource_type != "seed" and node.language == "sql" else RelType(
                tuple(node.columns), True, Props())  # fmt: skip
            stored = self._stored(node, again, base)
        finally:
            self.catalog, self.trust_unique_key = full, trust
        for tr in res.tests:
            if tr.verdict == "proven":
                st = stored.key_status(tr.test.columns)
                tr.independent = st is not None and (st[0] == "strict" or not tr.test.strict)
                if not tr.independent:
                    tr.note = ("proven only through the grain inferred from the SQL of an upstream table; "
                               "not counted as redundant in conservative mode")  # fmt: skip
        transparent = node.materialized in ("view", "ephemeral") and node.resource_type == "model"
        known = stored if transparent else RelType(stored.columns, True, Props())
        self.tested.add(node.catalog_name, self._apply_facts(known, node, facts), label=node.unique_id)

    def _infer(self, node: Node, res: ModelResult) -> RelType:
        try:
            sql, origin = self._sql(node)
        except RenderError as e:
            res.status, res.error = "render-error", str(e)[:300]
            return RelType(tuple(node.columns), True, Props())
        res.sql, res.sql_origin = sql, origin
        rendered = origin == "rendered" and self._renderer is not None
        calls = set(self.renderer.db_calls) if rendered else set()
        shape = sorted(self.renderer.db_shape) if rendered else []
        if shape:
            # the SQL was shaped by an answer the database never gave (the columns of a relation,
            # whether it exists): whatever it would prove says nothing about what dbt compiles
            res.status = "needs-database"
            res.error = (f"rendering needs a database ({', '.join(shape)}): the shape of the SQL depends on the "
                         "answer, so nothing is inferred from this offline render. Run `dbt compile` and point "
                         "grainlint at that manifest to analyse this model")  # fmt: skip
            return RelType(tuple(node.columns), True, Props())
        if rendered and self.renderer.db_assumed:
            res.notes.append("rendered assuming the relations it looks up exist (--assume-relations-exist)")
        an = Analyzer(self.catalog, self.m.dialect, self.options)
        try:
            a = an.analyze(sql, name=node.name)
        except Exception as e:  # noqa: BLE001 - never let one model stop the project
            res.status, res.error = "error", f"{type(e).__name__}: {e}"[:300]
            return RelType(tuple(node.columns), True, Props())
        res.analysis = a
        if a.error:
            res.status, res.error = "parse-error", a.error[:300]
            if calls:
                # the SQL is incomplete because a macro needed query results, not because it is invalid
                res.status = "needs-database"
                res.error = (f"rendering needs a database ({', '.join(sorted(calls))}); run `dbt compile` and point "
                             f"grainlint at that manifest to analyse this model. Parser said: {a.error}")[:300]  # fmt: skip
            return RelType(tuple(node.columns), True, Props())
        rel = a.rel
        if (
            node.materialized == "incremental"
            and node.raw_code
            and "is_incremental" in node.raw_code
            and origin == "rendered"
        ):
            # the grain must hold for the incremental branch of the query too
            try:
                a2 = self._incremental_branch(node)
            except RenderError as e:
                res.notes.append(f"incremental branch not analysed: {e}"[:200])
                rel = RelType(rel.columns, rel.open, Props((), (), frozenset(), {}, ()))
            else:
                keep: list[Key] = []
                for k in rel.keys:
                    st = a2.rel.key_status(k.cols) if ALL not in k.cols else None
                    if st is not None:
                        keep.append(Key(k.cols, k.strict and st[0] == "strict", k.basis))
                if len(keep) != len(rel.keys):
                    res.notes.append("some keys hold only for the full-refresh branch of the query")
                # a column that is the same literal in both branches is that literal in every run
                consts = {c: v for c, v in rel.props.consts.items() if a2.rel.props.consts.get(c) == v}
                rel = RelType(rel.columns, rel.open, Props(tuple(keep), rel.props.fds, rel.props.notnull & a2.rel.props.notnull,
                                                           consts, ()))  # fmt: skip
        return rel

    def _incremental_branch(self, node: Node) -> Analysis:
        """The analysis of the ``is_incremental()`` branch of a model; RenderError if there is none to trust."""
        sql2, _ = self._sql(node, incremental=True)
        if self.renderer.db_shape:
            raise RenderError(f"needs a database ({', '.join(sorted(self.renderer.db_shape))})")
        a2 = Analyzer(self.catalog, self.m.dialect, self.options).analyze(sql2, name=node.name)
        if a2.error:
            raise RenderError(a2.error)
        return a2

    def _stored(self, node: Node, res: ModelResult, rel: RelType) -> RelType:
        """Grain of the *stored* relation, which can differ from the grain of one run's SELECT."""
        if node.resource_type == "snapshot":
            return self._snapshot(node, rel)
        if node.materialized != "incremental":
            return rel
        uk = node.unique_key
        strategy = node.config.get("incremental_strategy")
        merges = uk is not None and strategy in MERGE_STRATEGIES
        # every stored row was produced by some run of this SQL, so per-row NOT NULL facts carry over
        nn = frozenset(c for c in rel.props.notnull if c in rel.columns)
        # ...and so does a column that every run writes as the same literal ('uniswap' AS project):
        # its value is in the SQL, not in the data.  (A value fixed only within a run, such as
        # WHERE day = <the latest day>, has no literal and is not kept.)
        consts = {c: v for c, v in rel.props.consts.items() if c in rel.columns}
        const_fds = tuple(FD(frozenset(), frozenset([c])) for c in consts)
        if not merges or uk is None:
            # append-only (or partition-overwrite): rows accumulate across runs
            if rel.keys:
                res.per_run_only = True
                res.notes.append("incremental without a merge key: per-run keys do not carry over to the table")
            return RelType(rel.columns, rel.open, Props((), const_fds, nn, consts, ()))
        st = rel.key_status(uk)
        keys: list[Key] = []
        # a merge matches with "=", so rows whose key holds a NULL are never replaced: the key is strict
        # only when its columns are NOT NULL
        strict = frozenset(uk) <= nn
        if st is not None:
            keys.append(Key(frozenset(uk), strict, st[1] | frozenset(["incremental merge on unique_key"])))
        elif self.trust_unique_key:
            keys.append(
                Key(frozenset(uk), strict, frozenset([f"config:{node.name}.unique_key (not proven for a batch)"]))
            )
        if rel.keys and (st is None or len(rel.keys) > 1):
            res.per_run_only = True
        return RelType(rel.columns, rel.open, Props(tuple(keys), const_fds, nn, consts, ()))

    def _snapshot(self, node: Node, rel: RelType) -> RelType:
        cols = tuple(
            dict.fromkeys([*list(rel.columns), "dbt_scd_id", "dbt_updated_at", "dbt_valid_from", "dbt_valid_to"])
        )
        b = frozenset(["snapshot"])
        keys = [Key(frozenset(["dbt_scd_id"]), True, b)]
        conds = []
        uk = node.unique_key
        if uk:
            keys.append(Key(frozenset(uk) | {"dbt_valid_from"}, False, b))
            conds.append(
                Cond(
                    "dbt_valid_to", "is_null", None, key=Key(frozenset(uk), False, frozenset(["snapshot current rows"]))
                )
            )
        return RelType(
            cols, rel.open, Props(tuple(keys), (), frozenset(["dbt_scd_id", "dbt_valid_from"]), {}, tuple(conds))
        )

    # ----------------------------------------------------------------- tests
    def _judge_tests(self, node: Node, res: ModelResult, stored: RelType, facts: list[TestFact]) -> None:
        for f in node.tests:
            if f.kind != "unique":
                continue
            if f.where:
                res.tests.append(TestResult(f, "conditional", note="test has a where filter; not evaluated"))
                continue
            lenient = "" if f.enforced else WARN_ONLY
            need_strict = f.strict
            st = stored.key_status(f.columns)
            own = f"config:{node.name}.unique_key"
            if st is not None and (st[0] == "strict" or not need_strict) and any(b.startswith(own) for b in st[1]):
                tr = TestResult(f, "declared", st[0], sorted(st[1]),
                                note="restates the incremental unique_key, which the query does not prove for a batch")  # fmt: skip
            elif st is not None and (st[0] == "strict" or not need_strict):
                tr = TestResult(f, "proven", st[0], sorted(st[1]))
            else:
                others = self._apply_facts(stored, node, facts, skip=f)
                st2 = others.key_status(f.columns)
                if st2 is not None and (st2[0] == "strict" or not need_strict):
                    tr = TestResult(f, "implied", st2[0], sorted(st2[1]), note="implied by other tests on this model")
                else:
                    tr = TestResult(f, "unproven", note=lenient)
                    if st is not None:
                        tr.note = "unique where non-NULL is proven, but this test also counts NULLs as duplicates"
            if len(f.columns) > 1:
                for k in stored.keys:
                    if (
                        k.cols
                        and k.cols < frozenset(f.columns)
                        and ALL not in k.cols
                        and not _same_key(stored, k, frozenset(f.columns))
                    ):
                        tr.narrower = tuple(sorted(k.cols))
                        break
            res.tests.append(tr)

    def _declarations(self, node: Node, constraints: bool = True) -> list[tuple[str, tuple[str, ...]]]:
        """The keys the model's configuration declares: ``unique_key``, contract constraints, ``meta``."""
        decls: list[tuple[str, tuple[str, ...]]] = []
        if node.unique_key and node.resource_type == "model":
            decls.append(("unique_key", node.unique_key))
        if constraints:
            decls.extend(
                (f"constraint:{c.name}", c.columns)
                for c in self.m.constraints.get(node.unique_id, [])
                if c.kind == "unique"
            )
        decls.extend((f.name, f.columns) for f in documented_keys(node))
        return decls

    def declared_grains(self, node: Node) -> list[Declared]:
        """Every grain the author declared for the model, as what a fan-out join is judged against.

        The configuration (``unique_key``, constraints, ``meta.grain`` / ``primary_key`` /
        ``unique_key``) and the uniqueness tests on the model.  A test with a ``where`` filter
        declares the grain of some rows only and is left out; a warn-only test still says what
        the author means the grain to be.
        """
        out = []
        for source, cols in self._declarations(node):
            label = "unique_key in config" if source == "unique_key" else source.replace("constraint:", "constraint ")
            out.append(Declared(cols, label))
        out += [Declared(t.columns, f"{t.name} test") for t in node.tests if t.kind == "unique" and not t.where]
        return list({d.columns: d for d in reversed(out)}.values())[::-1]

    def _judge_declared(self, node: Node, res: ModelResult, batch: RelType) -> None:
        decls = self._declarations(node, constraints=not self.trust_constraints)
        if res.status != "ok":
            return
        tested = {frozenset(t.columns) for t in node.tests if t.kind == "unique" and not t.where}
        merges = node.materialized == "incremental" and node.config.get("incremental_strategy") in MERGE_STRATEGIES
        # the model's own not_null tests say which key columns are never NULL
        with_nn = self._apply_facts(batch, node, [f for f in node.tests if f.kind == "not_null"])
        for source, cols in decls:
            cset = frozenset(cols)
            d = DeclaredResult(source, cols, "unknown", tested=cset in tested)
            st = batch.key_status(cols)
            if (source == "unique_key" and merges and st is not None and st[0] == "lax" and "assume:concat" in st[1]
                    and with_nn.nullable(cols)):  # fmt: skip
                # proven unique only among non-NULL keys because it is a CONCAT of nullable parts: a MERGE
                # never matches a NULL key, so those rows are inserted again on every run. Keys that are lax
                # only because upstream columns are not known to be non-NULL are not reported: almost every
                # key over source columns is, and that is noise rather than a finding
                diag = nullable_key(with_nn, cols)
                d.verdict, d.detail = "nullable", diag.message if diag else ""
            elif st is not None:
                d.verdict = "proven"
                # A key that leaves out only constant columns ('ethereum' AS blockchain) is the declared
                # key under a shorter name, not a narrower one: keys carry such columns on purpose, to
                # have one shape across models.  The same for a column that follows by convention (the
                # day determines the month), carried for partition pruning.
                narrower = next(
                    (k for k in batch.keys if k.cols and k.cols < cset and not _same_key(batch, k, cset)), None
                )
                if narrower is not None and any(b.startswith("convention:") for b in narrower.basis):
                    narrower = None
                if narrower is not None:
                    d.verdict = "narrower"
                    d.detail = (
                        f"{format_key(narrower)} alone is already unique; the declared key is wider than the grain"
                    )
            elif batch.keys:
                # constant columns of the declared key are no part of any reduced key: leave them out
                varying = cset - batch.props.closure(()).cols
                finer = next((k for k in batch.keys if varying < k.cols and ALL not in k.cols), None)
                if finer is not None:
                    d.verdict = "coarser"
                    d.detail = (
                        f"the query's provable grain is {format_key(finer)}, which is finer than the declared key; "
                        f"({', '.join(cols)}) is unique only if the extra column(s) never vary"
                    )
                else:
                    d.verdict = "unproven"
                    d.detail = f"the query's provable grain is {format_keys(batch.keys)}; the declared key does not follow from it"
            else:
                self._explain_unknown(res, d, cset)
            if source == "unique_key" and merges:
                self._null_by_construction(res, d, with_nn)
            res.declared.append(d)

    def _explain_unknown(self, res: ModelResult, d: DeclaredResult, cset: frozenset[str]) -> None:
        """No key at all could be proven.  Most such models read tables nobody declared a key for, and
        saying so about each would be noise.  Three shapes are worth a finding, because the query itself
        shows how a duplicate of the declared key can arise."""
        rel = res.analysis.rel if res.analysis else None
        cols = ", ".join(d.columns)
        union = next(
            (c for c in (rel.props.conds if rel else ()) if c.op == "union" and c.key and c.key.cols <= cset), None
        )
        fan = [j for j in res.joins if j.fans_out]
        if union is not None and union.key is not None:
            d.verdict = "unproven"
            d.detail = (
                f"{format_key(union.key)} is unique within each of the {union.value} UNION ALL branches, but nothing keeps "
                "two branches from producing the same key: no column tells the branches apart. Add one to the key, "
                "or deduplicate after the union"
            )
        elif fan:
            d.verdict = "unproven"
            d.detail = f"not provable, and the query contains {len(fan)} fan-out join(s)"
        elif rel is not None and rel.hidden is not None:
            h = rel.hidden
            basis = ", ".join(sorted(b for b in h.basis if not b.startswith("assume:"))[:3])
            d.verdict = "unproven"
            missing = ", ".join(h.missing)
            what = "which branch a row came from is not a column" if h.missing == (BRANCH,) else (
                f"{missing} {'is' if len(h.missing) == 1 else 'are'} not selected")  # fmt: skip
            d.detail = (
                f"the query returns one row per {h.describe()}{' [' + basis + ']' if basis else ''}, and {what}; "
                f"nothing (GROUP BY, DISTINCT, ROW_NUMBER() = 1) reduces those rows to one per ({cols}), so two of "
                "them can share the declared key"
            )

    def _null_by_construction(self, res: ModelResult, d: DeclaredResult, with_nn: RelType) -> None:
        """A key column that is NULL on some rows for sure: a MERGE can never match those rows."""
        rel = res.analysis.rel if res.analysis else None
        if rel is None:
            return
        nulls = [c for c in d.columns if c not in with_nn.props.notnull
                 and any(x.op == "null" and x.term == c for x in rel.props.conds)]  # fmt: skip
        if not nulls:
            return
        msg = (
            f"{', '.join(nulls)} {'is' if len(nulls) == 1 else 'are'} NULL on some rows: a literal NULL in the query (in at "
            "least one UNION ALL branch), or a column a convention pack marks as nullable. A MERGE never matches a NULL "
            "key, so those rows are inserted again on every run; COALESCE the column to a value, or leave it out of the key"
        )
        if d.verdict in ("unknown", "proven", "narrower"):
            d.verdict, d.detail = "nullable", msg
        else:
            d.detail = f"{d.detail}. Also: {msg}" if d.detail else msg


def _same_key(rel: RelType, k: Key, cols: frozenset[str]) -> bool:
    """Is ``cols`` (a superset of the key ``k``) the same key written with constant columns added?

    Then ``cols`` is unique exactly when ``k`` is, and a test or ``unique_key`` on ``cols`` is not
    wider than the grain.  Only constants count.  A column that ``k`` determines in some other way
    (``MAX(day)`` per customer) can change between runs, and a merge key that contains it is the
    mistake "wider than the grain" is there to report.
    """
    return cols - rel.props.closure(()).cols <= k.cols


def _judge_without_documentation(pa: ProjectAnalysis, base: ProjectAnalysis) -> None:
    """Take the verdicts of ``pa`` (documented grains trusted) from ``base`` (not trusted) wherever that matters.

    Nothing checks a documented grain, so trusting one may not make a test look redundant, nor say that another
    declared key is wrong (joins are different: what a documented grain says about them is reported). Comparing
    two analyses decides this without relying on the basis of a key, which names the facts a proof cites but not
    every fact it used.
    """
    for uid, r in pa.results.items():
        b = base.results[uid]
        tests = []
        for t, plain in zip(r.tests, b.tests, strict=True):
            if plain.verdict == "unproven" and t.verdict != "unproven":
                note = "follows only from a documented grain (meta), which is trusted but not checked"
                if not t.test.enforced:
                    note += f"; {WARN_ONLY}"
                tests.append(replace(plain, verdict="declared", strength=t.strength, basis=t.basis, note=note))
            else:
                tests.append(plain)
        r.tests = tests
        if r.status != b.status:  # the analysis of one model failed in one of the runs only
            r.declared = b.declared
            continue
        r.declared = [
            plain if d.verdict in DECLARED_ISSUES else d for d, plain in zip(r.declared, b.declared, strict=True)
        ]


def _strictify(keys: Iterable[Key], notnull: frozenset[str]) -> list[Key]:
    return [Key(k.cols, k.strict or (bool(k.cols) and k.cols <= notnull and ALL not in k.cols), k.basis) for k in keys]
