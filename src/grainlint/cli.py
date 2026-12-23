"""Command line interface.

::

    grainlint sql query.sql --catalog catalog.yml          # lint-style diagnostics
    grainlint sql query.sql --format annotate              # the SQL with grain comments
    grainlint dbt --manifest target/manifest.json          # whole-project summary
    grainlint dbt --format markdown -o grain-report.md     # full report
    grainlint catalog --manifest target/manifest.json -o grain-catalog.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__
from .analyzer import Analyzer, Options
from .diagnostics import annotate, diagnostics
from .intent import judge_fanouts, parse_grain
from .relation import Catalog

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .dbt import Manifest, ProjectAnalysis
    from .github import Annotation, Changes

FAIL_CHOICES = (
    "fanout", "unknown-join", "double-count", "unknown-grain", "redundant-test", "declared", "error", "warning",
)  # fmt: skip


def load_catalog(path: str) -> Catalog:
    """Read a catalog spec from JSON or YAML (see :meth:`Catalog.from_dict`)."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if path.endswith((".yml", ".yaml")):
        try:
            import yaml
        except ImportError as e:  # pragma: no cover
            raise SystemExit("reading a YAML catalog needs PyYAML (pip install pyyaml)") from e
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: a catalog is a mapping of relation name to spec")
    return Catalog.from_dict(data.get("relations", data))


def _options(args: argparse.Namespace) -> Options:
    return Options.strict() if args.strict else Options()


def _project(args: argparse.Namespace) -> ProjectAnalysis:
    from .dbt import analyze_manifest, load_manifest

    path = args.manifest or os.path.join(args.project_dir or ".", "target", "manifest.json")
    if not os.path.exists(path):
        raise SystemExit(f"manifest not found: {path} (run `dbt parse` or pass --manifest)")
    manifest = load_manifest(path, args.project_dir, use_disabled_tests=getattr(args, "use_disabled_tests", False))
    variables = json.loads(args.vars) if getattr(args, "vars", None) else None
    try:
        return _analyze(analyze_manifest, manifest, args, variables)
    except ValueError as e:  # an unknown convention pack, a malformed rule
        raise SystemExit(str(e)) from e


def _analyze(
    analyze_manifest: Callable[..., ProjectAnalysis],
    manifest: Manifest,
    args: argparse.Namespace,
    variables: dict[str, Any] | None,
) -> ProjectAnalysis:
    return analyze_manifest(
        manifest, options=_options(args), vars=variables, select=getattr(args, "select", None) or None,
        trust_unique_key=not getattr(args, "no_trust_unique_key", False),
        trust_constraints=getattr(args, "trust_constraints", False),
        trust_documented_grain=getattr(args, "trust_documented_grain", False),
        assume_relations_exist=getattr(args, "assume_relations_exist", False),
        conventions=getattr(args, "conventions", None) or None,
        conservative_tests=getattr(args, "conservative_tests", False),
    )  # fmt: skip


def _catalog(args: argparse.Namespace) -> tuple[Catalog, str | None]:
    if args.catalog:
        cat = load_catalog(args.catalog)
        if getattr(args, "conventions", None):
            from .conventions import load_conventions

            cat.conventions = load_conventions(args.conventions)
        return cat, None
    if args.manifest:
        pa = _project(args)
        cat, dialect = pa.catalog(), pa.manifest.dialect
    else:
        cat, dialect = Catalog(), None
    if getattr(args, "conventions", None) and not args.manifest:
        from .conventions import load_conventions

        try:
            cat.conventions = load_conventions(args.conventions)
        except ValueError as e:
            raise SystemExit(str(e)) from e
    return cat, dialect


def _changes(args: argparse.Namespace, cwd: str = ".") -> Changes | None:
    """What ``--changed-only BASE`` selects; it goes with ``--format github``."""
    from .github import Changes

    if not args.changed_only:
        return None
    if args.format != "github":
        raise SystemExit("--changed-only goes with --format github")
    try:
        return Changes.since(args.changed_only, cwd)
    except ValueError as e:
        raise SystemExit(f"--changed-only {args.changed_only}: {e}") from e


def _emit_github(found: list[Annotation], changes: Changes | None, cwd: str = ".") -> set[str]:
    """Print the annotations in scope as workflow commands; the ``--fail-on`` kinds that were among them."""
    from .github import overflow, render, select

    shown = select(found, changes, cwd)
    if shown:
        print(render(shown))
    note = overflow(shown)
    if note:
        print(note, file=sys.stderr)
    kinds = {k for a in shown for k in a.kinds}
    return kinds | {"warning"} if any(a.level == "warning" for a in shown) else kinds


def cmd_sql(args: argparse.Namespace) -> int:
    if args.changed_only and args.format != "github":
        raise SystemExit("--changed-only goes with --format github")
    changes = _changes(args)
    catalog, dialect = _catalog(args)
    dialect = args.dialect or dialect
    an = Analyzer(catalog, dialect, _options(args))
    files = args.files or ["-"]
    declared = [d for d in (parse_grain(g, "--grain") for g in args.grain or []) if d is not None]
    results: list[dict[str, Any]] = []
    found: list[Annotation] = []
    fail = set(args.fail_on or ())
    failed = False
    for path in files:
        sql = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        name = "<stdin>" if path == "-" else path
        a = an.analyze(sql, name=os.path.splitext(os.path.basename(name))[0] or "query")
        judge_fanouts(a, declared)
        diags = diagnostics(a, verbose=args.verbose)
        unseen = (
            [] if a.error or a.rel.open else [(d, c) for d in declared for c in d.columns if c not in a.rel.columns]
        )
        for g, c in unseen:
            print(f"grainlint: {name}: --grain {g.text}: the result has no column {c}", file=sys.stderr)
        if changes is None or changes.has(path):
            failed |= "unknown-grain" in fail and not a.rel.keys
        if changes is None:  # otherwise only what is reported counts, see below
            failed |= bool(
                ("error" in fail and a.error)
                or ("fanout" in fail and any(d.code == "GL02" and d.severity == "warning" for d in diags))
                or ("unknown-join" in fail and any(d.code == "GL03" for d in diags))
                or ("double-count" in fail and any(d.code == "GL05" for d in diags))
            )
        if args.format == "json":
            d = a.to_dict()
            d["file"] = name
            d["diagnostics"] = [x.to_dict() for x in diags]
            results.append(d)
        elif args.format == "github":
            from .github import sql_annotations

            found += sql_annotations(a, name, verbose=args.verbose)
        elif args.format == "annotate":
            if len(files) > 1:
                print(f"-- {name}")
            print(annotate(sql, a, verbose=args.verbose))
        else:
            for diag in diags:
                print(diag.format(name))
    if args.format == "json":
        print(json.dumps(results if len(results) != 1 else results[0], indent=2))
    if args.format == "github":
        failed |= bool(fail & _emit_github(found, changes))
    return 1 if failed else 0


def cmd_dbt(args: argparse.Namespace) -> int:
    from .report import project_markdown, project_text

    if args.changed_only and args.format != "github":
        raise SystemExit("--changed-only goes with --format github")
    changes = _changes(args)
    pa = _project(args)
    root = pa.manifest.project_dir or args.project_dir or "."
    reported: set[str] = set()
    if args.format == "github":
        from .github import project_annotations

        reported = _emit_github(project_annotations(pa, root, verbose=args.verbose, changes=changes), changes)
        text = ""
    elif args.format == "json":
        text = json.dumps(pa.to_dict(with_sql=args.with_sql), indent=1)
    elif args.format == "markdown":
        text = project_markdown(pa, limit=args.limit)
    else:
        text = project_text(pa)
        if args.show:
            text += "\n" + _show(pa, args.show, args.limit)
    if args.format == "github":
        pass  # the annotations are already on stdout, where GitHub reads them
    elif args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text if text.endswith("\n") else text + "\n")
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        print(text)
    fail = set(args.fail_on or ())
    if changes is not None:
        # a check on a pull request fails for what it reports, not for what was there before
        from .github import model_changed

        redundant = "redundant-test" in fail and any(
            model_changed(pa, r, root, changes) for r, _ in pa.redundant_tests()
        )
        return 1 if fail & reported or redundant else 0
    c = pa.summary()["join_cardinality"]
    failed = (
        ("redundant-test" in fail and pa.redundant_tests())
        or ("fanout" in fail and pa.fanout_joins())
        or ("unknown-join" in fail and c.get("unknown"))
        or ("double-count" in fail and pa.double_counts())
        or ("declared" in fail and pa.declared_issues())
        or ("error" in fail and any(r.status != "ok" for r in pa.models()))
        or ("warning" in fail and "warning" in reported)
    )
    return 1 if failed else 0


def _show(pa: ProjectAnalysis, what: Sequence[str], limit: int) -> str:
    out: list[str] = []

    def block(title: str, rows: list[str]) -> None:
        out.append(f"\n{title} ({len(rows)})")
        out.extend("  " + r for r in rows[:limit])
        if len(rows) > limit:
            out.append(f"  ... {len(rows) - limit} more (raise --limit)")

    if "grain" in what:
        block(
            "grain per model",
            [f"{r.name}: {r.grain if r.status == 'ok' else r.status}  [{r.grain_origin}]" for r in pa.models()],
        )
    if "redundant-tests" in what:
        block("unique tests already proven by the SQL", [
            f"{r.name}: {t.test.name} ({', '.join(t.test.columns)})  [{', '.join(t.basis)}]" for r, t in pa.redundant_tests()
        ])  # fmt: skip
    if "double-counts" in what:
        block("aggregates that double count", [f"{r.node.path}:{i.line}: {i.message}" for r, i in pa.double_counts()])
    if "declared" in what:
        block("declared keys not proven", [
            f"{r.name}: {d.source} ({', '.join(d.columns)}) {d.verdict}{': ' + d.detail if d.detail else ''}"
            for r, d in pa.declared_issues()
        ])  # fmt: skip
    if "fanout" in what:
        block("fan-out joins", [f"{r.node.path}:{j.line}: {j.message}" for r, j in pa.fanout_joins()])
    if "unknown-joins" in what:
        block("unknown-granularity joins", [f"{r.node.path}:{j.line}: {j.message}" for r, j in pa.unknown_joins()])
    return "\n".join(out)


def cmd_catalog(args: argparse.Namespace) -> int:
    pa = _project(args)
    relations = pa.catalog().to_dict()
    data = {"dialect": pa.manifest.dialect, "relations": relations}
    text = json.dumps(data, indent=1)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print(f"wrote {args.output} ({len(relations)} relations)", file=sys.stderr)
    else:
        print(text)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grainlint", description="Infer the grain (unique key) of SQL by static analysis.")
    p.add_argument("--version", action="version", version=f"grainlint {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--strict", action="store_true",
                        help="use no assumptions (hash/cast/concat/coalesce injectivity, convention packs)")  # fmt: skip
        sp.add_argument("--conventions", action="append", metavar="PACK",
                        help="assume the keys a naming convention gives undeclared tables: a built-in pack (dune) "
                             "or a YAML/JSON file of rules; repeatable")  # fmt: skip
        sp.add_argument("--fail-on", action="append", choices=FAIL_CHOICES,
                        help="exit 1 when this kind of finding exists; 'warning': when --format github reported a "
                             "warning-level annotation (after --changed-only)")  # fmt: skip
        sp.add_argument("--changed-only", "--diff-base", metavar="BASE", dest="changed_only",
                        help="with --format github: report only files changed against the merge base with BASE "
                             "(git diff); in them every warning, and the notices on changed lines")  # fmt: skip

    def dbt_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--manifest", help="path to manifest.json (default: <project-dir>/target/manifest.json)")
        sp.add_argument("--project-dir", help="dbt project directory (for dbt_project.yml vars)")
        sp.add_argument("--vars", help="JSON object of dbt vars")
        sp.add_argument("--no-trust-unique-key", action="store_true",
                        help="do not take an incremental model's unique_key as the table's key unless the SQL proves it")  # fmt: skip
        sp.add_argument("--trust-constraints", action="store_true", help="treat model contract constraints as facts")
        sp.add_argument("--trust-documented-grain", action="store_true",
                        help="treat meta.grain, meta.primary_key and meta.unique_key that name columns as facts "
                             "downstream; tests that rest on them are still kept")  # fmt: skip
        sp.add_argument("--conservative-tests", action="store_true",
                        help="count a unique test as redundant only when its proof rests on upstream tests, "
                             "not on the grain inferred from the SQL of an upstream table")  # fmt: skip
        sp.add_argument("--assume-relations-exist", action="store_true",
                        help="offline rendering: answer adapter.get_relation with 'it exists' instead of reporting "
                             "the model as needs-database")  # fmt: skip
        sp.add_argument("--use-disabled-tests", action="store_true",
                        help="treat uniqueness tests switched off with enabled: false as facts")  # fmt: skip

    s = sub.add_parser("sql", help="analyse SQL files (or stdin)")
    s.add_argument("files", nargs="*", help="SQL files; '-' or nothing reads stdin")
    s.add_argument("--dialect", help="sqlglot dialect (snowflake, bigquery, postgres, duckdb, ...)")
    s.add_argument("--catalog", help="JSON/YAML file of known relations and their keys")
    s.add_argument("--format", choices=("text", "json", "annotate", "github"), default="text",
                   help="github: GitHub Actions workflow commands, shown as annotations on a pull request")  # fmt: skip
    s.add_argument("-v", "--verbose", action="store_true", help="also report grain-preserving joins")
    s.add_argument("--grain", action="append", metavar="COLS",
                   help="the grain the result is meant to have, as its columns ('order_id, sku'): a fan-out join that "
                        "produces rows at that grain is intended and reported as information, one that breaks it "
                        "says so; repeatable when the result has several keys")  # fmt: skip
    dbt_args(s)
    common(s)
    s.set_defaults(func=cmd_sql)

    d = sub.add_parser("dbt", help="analyse a whole dbt project from its manifest.json")
    dbt_args(d)
    d.add_argument("--select", nargs="*", help="only report these models (their upstreams are still analysed)")
    d.add_argument("--format", choices=("text", "json", "markdown", "github"), default="text",
                   help="github: GitHub Actions workflow commands, shown as annotations on a pull request")  # fmt: skip
    d.add_argument("-v", "--verbose", action="store_true",
                   help="--format github: also annotate what is reported as information (grains, intended fan-outs)")  # fmt: skip
    d.add_argument("--show", action="append", default=[],
                   choices=("grain", "redundant-tests", "double-counts", "declared", "fanout", "unknown-joins"))  # fmt: skip
    d.add_argument("--limit", type=int, default=50, help="rows per section")
    d.add_argument("--with-sql", action="store_true", help="include rendered SQL and per-SELECT grains in JSON output")
    d.add_argument("-o", "--output", help="write to a file")
    common(d)
    d.set_defaults(func=cmd_dbt)

    c = sub.add_parser(
        "catalog", help="export every model's grain as a catalog file (for the SQLFluff plugin / editor)"
    )
    dbt_args(c)
    c.add_argument("-o", "--output")
    c.add_argument("--strict", action="store_true")
    c.set_defaults(func=cmd_catalog)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except BrokenPipeError:  # pragma: no cover
        return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
