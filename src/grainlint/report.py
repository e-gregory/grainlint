"""Human-readable reports for a whole dbt project."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .relation import format_key

if TYPE_CHECKING:
    from .dbt.project import ModelResult, ProjectAnalysis

__all__ = ["project_markdown", "project_text"]


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "n/a"


def _loc(r: ModelResult, line: int | None = None) -> str:
    return f"`{r.node.path}`" + (f" line {line}" if line else "")


def project_text(pa: ProjectAnalysis) -> str:
    s = pa.summary()
    c = s["join_cardinality"]
    # "fan-out" counts what --show fanout lists; deliberate cross joins are reported on their own
    fan = c.get("one_to_many", 0) + c.get("many_to_many", 0)
    cross = f", {c['cross']} cross" if c.get("cross") else ""
    lines = [
        f"{pa.manifest.project_name or 'project'}: {s['models']} models, {s['analysed']} analysed in {s['seconds']}s",
        (
            f"  grain known for {s['grain_known']} models ({s['grain_inferred']} inferred from SQL, "
            f"{s['grain_origin'].get('tested', 0)} from tests, {s['grain_origin'].get('declared', 0)} declared)"
        ),
        (
            f"  unique tests: {s['unique_tests']} total, {s['unique_tests_proven']} already proven by static analysis "
            f"({s['unique_tests_proven_without_assumptions']} without any assumption), "
            f"{s['unique_tests_implied_by_sibling']} implied by another test"
        ),
        (
            f"  joins: {s['joins']} total, {fan} fan-out{cross}, {c.get('unknown', 0)} unknown granularity, "
            f"{c.get('many_to_one', 0)} many-to-one, {c.get('one_to_one', 0)} one-to-one"
        ),
        f"  declared unique_key checks: {s['declared_checked']} checked, {s['declared_issues']} not proven or mismatched",
        f"  double-counting aggregates: {len(pa.double_counts())}",
    ]
    hit, broke = s["fanouts_matching_declared_grain"], s["fanouts_breaking_declared_grain"]
    if hit or broke:
        lines.insert(4, f"  fan-outs judged against the declared grain: {hit} produce it (intended, reported as "
                        f"information), {broke} break it")  # fmt: skip
    bad = {k: v for k, v in s["status"].items() if k != "ok"}
    if bad:
        lines.append("  not analysed: " + ", ".join(f"{v} {k}" for k, v in sorted(bad.items())))
    if s.get("unique_tests_disabled"):
        lines.append(_disabled_warning(s["unique_tests_disabled"]))
    lines += [f"  documented grain not trusted: {t}" for t in _unused_grains(pa)]
    return "\n".join(lines)


def _unused_grains(pa: ProjectAnalysis, limit: int = 10) -> list[str]:
    rows = [f"{r.name}: {why}" for r in pa.results.values() for why in r.unused_grains]
    return rows[:limit] + ([f"... and {len(rows) - limit} more (all in the JSON notes)"] if len(rows) > limit else [])


def _disabled_warning(n: int) -> str:
    return (f"  warning: {n} uniqueness test(s) are disabled in this project, so the grains they assert are unknown "
            "here and findings that depend on them are missing; --use-disabled-tests treats them as facts")  # fmt: skip


def project_markdown(pa: ProjectAnalysis, limit: int = 50) -> str:
    s = pa.summary()
    c = s["join_cardinality"]
    out: list[str] = [f"# Grain report: {pa.manifest.project_name or 'dbt project'}", ""]
    out += [
        "| | |", "|---|---|",
        f"| Models | {s['models']} ({s['analysed']} analysed, {_pct(s['analysed'], s['models'])}) |",
        f"| Grain known | {s['grain_known']} ({s['grain_inferred']} inferred from SQL alone) |",
        f"| `unique` tests | {s['unique_tests']} |",
        f"| ... already proven by the SQL | {s['unique_tests_proven']} ({s['unique_tests_proven_without_assumptions']} with no assumptions) |",
        f"| ... implied by a sibling test | {s['unique_tests_implied_by_sibling']} |",
        f"| Joins | {s['joins']} |",
        f"| ... fan-out | {c.get('one_to_many', 0) + c.get('many_to_many', 0)} |",
        f"| ... producing the declared grain (intended) | {s['fanouts_matching_declared_grain']} |",
        f"| ... breaking the declared grain | {s['fanouts_breaking_declared_grain']} |",
        f"| ... cross | {c.get('cross', 0)} |",
        f"| ... unknown granularity | {c.get('unknown', 0)} |",
        f"| Double-counting aggregates | {len(pa.double_counts())} |",
        f"| Declared keys not proven / mismatched | {s['declared_issues']} of {s['declared_checked']} |",
        "",
    ]  # fmt: skip
    if s.get("unique_tests_disabled"):
        out += [f"> **Warning:** {_disabled_warning(s['unique_tests_disabled']).strip()[len('warning: ') :]}", ""]
    if unused := _unused_grains(pa):
        out += ["Documented grains not trusted:", "", *(f"- {t}" for t in unused), ""]

    def section(title: str, rows: list[str], total: int, blurb: str) -> None:
        out.append(f"## {title} ({total})")
        out.append("")
        out.append(blurb)
        out.append("")
        out.extend(rows[:limit])
        if total > limit:
            out.append(f"- ... and {total - limit} more")
        out.append("")

    red = pa.redundant_tests()
    rows = []
    for r, t in sorted(red, key=lambda x: (bool(x[1].assumptions), x[0].name)):
        how = ", ".join(b for b in t.basis if not b.startswith("assume:")) or "derived"
        extra = f"; assumes {', '.join(a.split(':', 1)[1] for a in t.assumptions)}" if t.assumptions else ""
        rows.append(f"- `{r.name}`: `{t.test.name}` on ({', '.join(t.test.columns)}) — proven by {how}{extra}")
    section("Unique tests the SQL already proves", rows, len(red),
            "These tests cannot fail unless an upstream test fails first: the model's SQL guarantees the key.")  # fmt: skip

    wide = [(r, t) for r in pa.models() for t in r.tests if t.narrower]
    rows = [f"- `{r.name}`: test on ({', '.join(t.test.columns)}) but ({', '.join(t.narrower)}) alone is already unique"
            for r, t in wide if t.narrower]  # fmt: skip
    section("Unique tests on a wider key than the grain", rows, len(wide),
            "The tested column combination contains a smaller key, so the test is weaker than the model's real grain.")  # fmt: skip

    dc = pa.double_counts()
    rows = [f"- {_loc(r, i.line)}: {i.message}" for r, i in dc]
    section("Aggregates that double count", rows, len(dc),
            "A SUM/AVG over columns of a table whose rows are repeated, within a group, by a fan-out join.")  # fmt: skip

    decl = pa.declared_issues()
    rows = [f"- `{r.name}`: {d.source} ({', '.join(d.columns)}) is **{d.verdict}**"
            + (f" — {d.detail}" if d.detail else "") + ("" if d.tested else " (no test covers it)") for r, d in decl]  # fmt: skip
    section("Declared keys the SQL does not prove", rows, len(decl),
            "`unique_key` configs (and declared grains) that the query's own logic does not establish.")  # fmt: skip

    fan = pa.fanout_joins()
    rows = [f"- {_loc(r, j.line)}: {j.message}" for r, j in fan]
    section("Fan-out joins", rows, len(fan),
            "Joins where one side is provably not unique on the join key. A fan-out that produces the grain the model "
            "declares is intended and not listed; one that breaks it says so.")  # fmt: skip

    unk = pa.unknown_joins()
    rows = [f"- {_loc(r, j.line)}: {j.message}" for r, j in unk]
    section("Unknown-granularity joins", rows, len(unk),
            "Joins against a relation with no known unique key: add a test or a key upstream to make these checkable.")  # fmt: skip

    out.append("## Grain per model")
    out.append("")
    out.append("| model | grain | source |")
    out.append("|---|---|---|")
    for r in pa.models()[: limit * 4]:
        out.append(f"| `{r.name}` | {_cell(r)} | {r.grain_origin} |")
    return "\n".join(out) + "\n"


def _cell(r: ModelResult) -> str:
    if r.status != "ok":
        return f"*{r.status}*"
    keys = r.known.keys
    if not keys:
        return "unknown"
    text = " \\| ".join(format_key(k) for k in keys[:3])
    return text + (" \\| ..." if len(keys) > 3 else "")


def project_json(pa: ProjectAnalysis, with_sql: bool = False) -> dict[str, Any]:
    return pa.to_dict(with_sql)
