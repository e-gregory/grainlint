"""Reading dbt's ``manifest.json``: the DAG, SQL, macros and the tests that assert grain."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from grainlint.relation import norm

_IDENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_$]*$|^"[^"]+"$|^`[^`]+`$')

DIALECTS = {
    "snowflake": "snowflake", "bigquery": "bigquery", "postgres": "postgres", "redshift": "redshift",
    "databricks": "databricks", "spark": "spark", "duckdb": "duckdb", "trino": "trino", "athena": "athena",
    "clickhouse": "clickhouse", "sqlserver": "tsql", "fabric": "tsql", "synapse": "tsql", "mysql": "mysql",
    "oracle": "oracle", "sqlite": "sqlite", "starrocks": "starrocks", "doris": "doris", "teradata": "teradata",
    "dremio": "dremio", "materialize": "materialize", "risingwave": "risingwave",
}  # fmt: skip


@dataclass(frozen=True)
class TestFact:
    """A dbt test (or constraint) that asserts uniqueness or non-nullness."""

    unique_id: str
    name: str  # "unique", "dbt_utils.unique_combination_of_columns", ...
    kind: str  # unique | not_null
    columns: tuple[str, ...]
    strict: bool = False  # NULLs compare equal (GROUP BY semantics) rather than being exempt
    where: str | None = None
    severity: str = "error"
    origin: str = "test"  # test | constraint | meta
    #: False when the test cannot be relied on downstream: severity warn, a lenient error_if, a row limit
    enforced: bool = True

    @property
    def label(self) -> str:
        return f"{self.origin}:{self.name}({', '.join(self.columns)})"


@dataclass
class Node:
    unique_id: str
    name: str
    resource_type: str  # model | seed | snapshot | source
    package_name: str = ""
    relation_name: str | None = None
    database: str | None = None
    schema: str | None = None
    alias: str | None = None
    raw_code: str | None = None
    compiled_code: str | None = None
    language: str = "sql"
    materialized: str | None = None
    depends_on: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    columns: list[str] = field(default_factory=list)
    path: str = ""
    #: the YAML file that describes the model, relative to its project
    patch_path: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    tests: list[TestFact] = field(default_factory=list)
    refs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def unique_key(self) -> tuple[str, ...] | None:
        """``unique_key`` config as plain column names, or ``None`` if absent / an expression."""
        return _key_columns(self.config.get("unique_key"))

    @property
    def catalog_name(self) -> str:
        return self.relation_name or f"__dbt__cte__{self.name}"


def _key_columns(v: Any) -> tuple[str, ...] | None:
    if not v:
        return None
    items = [v] if isinstance(v, str) else list(v) if isinstance(v, (list, tuple)) else None
    if not items:
        return None
    out = []
    for i in items:
        if not isinstance(i, str) or not _IDENT.match(i.strip()):
            return None
        out.append(norm(i))
    return tuple(out)


def _columns_arg(v: Any) -> tuple[str, ...] | None:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, (list, tuple)) or not v:
        return None
    out = []
    for i in v:
        if not isinstance(i, str) or not _IDENT.match(i.strip()):
            return None
        out.append(norm(i))
    return tuple(out)


def test_fact(node: Mapping[str, Any], ignore_enabled: bool = False) -> TestFact | None:
    """Translate a manifest test node into a uniqueness / not-null fact, if it is one."""
    meta = node.get("test_metadata") or {}
    name = meta.get("name")
    if not name:
        return None
    ns = meta.get("namespace")
    full = f"{ns}.{name}" if ns else name
    kw = meta.get("kwargs") or {}
    cfg = node.get("config") or {}
    severity = str(cfg.get("severity") or "error").lower()
    error_if = str(cfg.get("error_if") or "!= 0").replace(" ", "")
    enforced = (severity == "error" and error_if in ("!=0", ">0", ">=1") and not cfg.get("limit")
                and (ignore_enabled or cfg.get("enabled", True)))  # fmt: skip
    common = {
        "unique_id": node["unique_id"],
        "name": full,
        "where": cfg.get("where"),
        "severity": severity,
        "enforced": bool(enforced),
    }
    col = kw.get("column_name") or node.get("column_name")
    if full in (
        "unique",
        "dbt_expectations.expect_column_values_to_be_unique",
        "dbt_constraints.unique_key",
        "elementary.unique",
    ):
        cols = _columns_arg(kw.get("column_names")) or _columns_arg(col)
        return TestFact(kind="unique", columns=cols, **common) if cols else None
    if full in {"not_null", "dbt_expectations.expect_column_values_to_not_be_null"}:
        cols = _columns_arg(col)
        return TestFact(kind="not_null", columns=cols, **common) if cols else None
    # dbt_utils, or a project-local copy. Not variants such as incremental_unique_combination_of_columns:
    # those check only recent rows, which says nothing about the whole table
    if name == "unique_combination_of_columns":
        cols = _columns_arg(kw.get("combination_of_columns"))
        return TestFact(kind="unique", columns=cols, strict=True, **common) if cols else None
    if full == "dbt_expectations.expect_compound_columns_to_be_unique":
        cols = _columns_arg(kw.get("column_list"))
        return TestFact(kind="unique", columns=cols, **common) if cols else None
    if full == "dbt_constraints.primary_key":
        cols = _columns_arg(kw.get("column_names")) or _columns_arg(col)
        return TestFact(kind="unique", columns=cols, strict=False, **common) if cols else None
    return None


def _constraint_facts(node: Mapping[str, Any]) -> list[TestFact]:
    out = []
    uid = node["unique_id"]
    for c in node.get("constraints") or []:
        cols = _columns_arg(c.get("columns"))
        t = str(c.get("type") or "").lower()
        if cols and t in ("primary_key", "unique"):
            out.append(TestFact(uid, t, "unique", cols, origin="constraint"))
            if t == "primary_key":
                out.append(TestFact(uid, "not_null", "not_null", cols, origin="constraint"))
    for cname, col in (node.get("columns") or {}).items():
        for c in col.get("constraints") or []:
            t = str(c.get("type") or "").lower()
            if t in ("primary_key", "unique"):
                out.append(TestFact(uid, t, "unique", (norm(cname),), origin="constraint"))
            if t in ("primary_key", "not_null"):
                out.append(TestFact(uid, "not_null", "not_null", (norm(cname),), origin="constraint"))
    return out


def documented_keys(node: Node) -> list[TestFact]:
    """Grains written in ``meta`` (``grain``, ``primary_key``, ``unique_key``) as uniqueness claims.

    Prose (``grain: one row per customer``) names no columns and is left out.
    """
    out = []
    for key in ("grain", "primary_key", "unique_key"):
        v = node.meta.get(key)
        cols = [v] if isinstance(v, str) else v if isinstance(v, list) else None
        if cols and all(isinstance(c, str) and c.replace("_", "").isalnum() for c in cols):
            columns = tuple(norm(c) for c in cols)
            out.append(TestFact(node.unique_id, f"meta.{key}", "unique", columns, origin="meta"))
    return out


class Manifest:
    def __init__(self, data: Mapping[str, Any], project_dir: str | None = None, use_disabled_tests: bool = False):
        self.raw = data
        #: uniqueness / not-null tests switched off with ``enabled: false``; facts only with ``use_disabled_tests``
        self.disabled_tests: list[TestFact] = []
        self.use_disabled_tests = use_disabled_tests
        md = data.get("metadata") or {}
        self.adapter_type: str = md.get("adapter_type") or "snowflake"
        self.project_name: str = md.get("project_name") or ""
        self.dbt_version: str = md.get("dbt_version") or ""
        self.dialect: str | None = DIALECTS.get(self.adapter_type)
        self.project_dir = project_dir
        self.macros: Mapping[str, Any] = data.get("macros") or {}
        self.nodes: dict[str, Node] = {}
        self.constraints: dict[str, list[TestFact]] = {}
        for uid, n in (data.get("nodes") or {}).items():
            rt = n.get("resource_type")
            if rt not in ("model", "seed", "snapshot"):
                continue
            cfg = n.get("config") or {}
            self.nodes[uid] = Node(
                unique_id=uid, name=n.get("name") or uid, resource_type=rt, package_name=n.get("package_name") or "",
                relation_name=n.get("relation_name"), database=n.get("database"), schema=n.get("schema"),
                alias=n.get("alias"), raw_code=n.get("raw_code") or n.get("raw_sql"),
                compiled_code=n.get("compiled_code") or n.get("compiled_sql"), language=n.get("language") or "sql",
                materialized=cfg.get("materialized"),
                depends_on=list(dict.fromkeys((n.get("depends_on") or {}).get("nodes") or [])), config=dict(cfg),
                columns=[norm(c) for c in (n.get("columns") or {})], path=n.get("original_file_path") or n.get("path") or "",
                patch_path=(n.get("patch_path") or "").partition("://")[2],
                description=n.get("description") or "", tags=list(n.get("tags") or []), meta=dict(n.get("meta") or {}),
                refs=list(n.get("refs") or []),
            )  # fmt: skip
            cf = _constraint_facts(n)
            if cf:
                self.constraints[uid] = cf
        for uid, s in (data.get("sources") or {}).items():
            self.nodes[uid] = Node(
                unique_id=uid, name=f"{s.get('source_name')}.{s.get('name')}", resource_type="source",
                package_name=s.get("package_name") or "", relation_name=s.get("relation_name"),
                database=s.get("database"), schema=s.get("schema"), alias=s.get("identifier") or s.get("name"),
                columns=[norm(c) for c in (s.get("columns") or {})], path=s.get("original_file_path") or "",
                description=s.get("description") or "", tags=list(s.get("tags") or []), meta=dict(s.get("meta") or {}),
                config={"source_name": s.get("source_name"), "table_name": s.get("name")},
            )  # fmt: skip
        self._attach_tests(data)
        self._by_name: dict[str, list[Node]] = {}
        for n in self.nodes.values():
            if n.resource_type != "source":
                self._by_name.setdefault(n.name, []).append(n)
        self._sources = {(n.config.get("source_name"), n.config.get("table_name")): n
                         for n in self.nodes.values() if n.resource_type == "source"}  # fmt: skip
        self.vars = _project_vars(project_dir, self.project_name)

    def _attach_tests(self, data: Mapping[str, Any]) -> None:
        tests = [(n, False) for n in (data.get("nodes") or {}).values()]
        # dbt moves disabled nodes out of "nodes" into "disabled": {unique_id: [node, ...]}
        tests += [
            (n, True) for group in (data.get("disabled") or {}).values() for n in (group or []) if isinstance(n, dict)
        ]
        for n, in_disabled in tests:
            if n.get("resource_type") != "test":
                continue
            disabled = in_disabled or (n.get("config") or {}).get("enabled") is False
            fact = test_fact(n, ignore_enabled=True) if disabled else test_fact(n)
            if fact is None:
                continue
            if disabled:
                if fact.kind == "unique":
                    self.disabled_tests.append(fact)
                if not self.use_disabled_tests:
                    continue
            target = n.get("attached_node")
            if not target:
                deps = (n.get("depends_on") or {}).get("nodes") or []
                target = deps[-1] if len(deps) == 1 else None
            node = self.nodes.get(target or "")
            if node is not None:
                node.tests.append(fact)

    # ---------------------------------------------------------------- lookups
    def models(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.resource_type in ("model", "snapshot", "seed")]

    def resolve_ref(self, current: Node | None, *args: Any, **kwargs: Any) -> Node | None:
        names = [a for a in args if isinstance(a, str)]
        if not names:
            return None
        name = names[-1]
        package = names[0] if len(names) > 1 else None
        version = kwargs.get("version", kwargs.get("v"))
        cands = self._by_name.get(name, [])
        if current is not None:
            deps = set(current.depends_on)
            in_deps = [c for c in cands if c.unique_id in deps]
            if in_deps:
                cands = in_deps
        if package:
            cands = [c for c in cands if c.package_name == package] or cands
        if version is not None:
            v = [c for c in cands if c.unique_id.endswith(f".v{version}")]
            cands = v or cands
        if len(cands) > 1 and current is not None:
            same = [c for c in cands if c.package_name == current.package_name]
            cands = same or cands
        return cands[0] if cands else None

    def resolve_source(self, source_name: str, table_name: str) -> Node | None:
        return self._sources.get((source_name, table_name))

    def order(self) -> list[Node]:
        """Models, seeds and snapshots in dependency order (cycles broken arbitrarily).

        The order depends only on the node ids, not on the order in which dbt happened to
        write them, so reports and lineage exports are the same on every machine.
        """
        out: list[Node] = []
        state: dict[str, int] = {}
        for root in sorted(self.nodes):
            if root in state or self.nodes[root].resource_type == "source":
                continue
            stack: list[tuple[str, Iterable[str]]] = [(root, iter(sorted(self.nodes[root].depends_on)))]
            state[root] = 1
            while stack:
                uid, it = stack[-1]
                advanced = False
                for dep in it:
                    d = self.nodes.get(dep)
                    if d is None or d.resource_type == "source" or dep in state:
                        continue
                    state[dep] = 1
                    stack.append((dep, iter(sorted(d.depends_on))))
                    advanced = True
                    break
                if not advanced:
                    stack.pop()
                    state[uid] = 2
                    out.append(self.nodes[uid])
        return out


def _project_vars(project_dir: str | None, project_name: str) -> dict[str, Any]:
    if not project_dir:
        return {}
    path = os.path.join(project_dir, "dbt_project.yml")
    if not os.path.exists(path):
        return {}
    try:
        import yaml

        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
    except Exception:  # noqa: BLE001 - dbt_project.yml vars are optional: any unreadable file means none
        return {}
    out: dict[str, Any] = {}
    raw = doc.get("vars") or {}
    for k, v in raw.items():
        if isinstance(v, dict) and k == (doc.get("name") or project_name):
            continue
        out[k] = v
    scoped = raw.get(doc.get("name") or project_name)
    if isinstance(scoped, dict):
        out.update(scoped)
    return out


def load_manifest(path_or_data: str | os.PathLike[str] | Mapping[str, Any], project_dir: str | None = None,
                  use_disabled_tests: bool = False) -> Manifest:  # fmt: skip
    if isinstance(path_or_data, Mapping):
        return Manifest(path_or_data, project_dir, use_disabled_tests)
    path = os.fspath(path_or_data)
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if project_dir is None:
        guess = os.path.dirname(os.path.dirname(os.path.abspath(path)))
        if os.path.exists(os.path.join(guess, "dbt_project.yml")):
            project_dir = guess
    return Manifest(data, project_dir, use_disabled_tests)
