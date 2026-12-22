"""Build a corpus of real dbt models from an analysed project.

    python -m tests.corpus.make_corpus --manifest target/manifest.json --out tests/corpus/gitlab \\
        --env SNOWFLAKE_PROD_DATABASE=PROD ...

For each chosen model it stores the SQL grainlint analysed and the grain of
every relation that SQL reads, which is all that is needed to analyse the
model again without the project.  Models are chosen by what they exercise
(double counting, unknown joins, deduplication, set operations, ...), a
fixed number per category, smallest first, so the choice is reproducible.
"""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import TYPE_CHECKING

from grainlint.dbt import analyze_manifest

if TYPE_CHECKING:
    from grainlint.dbt.project import ModelResult

PER_CATEGORY = 6
MAX_SQL = 9_000


def categories(r: ModelResult) -> list[str]:
    a = r.analysis
    if a is None:
        return []
    cards = {j.cardinality for j in a.joins}
    basis = {b for k in r.inferred.keys for b in k.basis}
    sql = (r.sql or "").lower()
    out = []
    if any(i.code == "fanout-aggregate" for i in a.issues):
        out.append("double-counting")
    out.extend(
        f"join-{card}"
        for card in ("unknown", "one_to_one", "many_to_many", "one_to_many", "range", "explode", "anti", "cross")
        if card in cards
    )
    if "ROW_NUMBER" in basis:
        out.append("dedupe-row-number")
    if "DISTINCT" in basis:
        out.append("distinct")
    if "GROUP BY" in basis and not a.joins:
        out.append("group-by")
    if " union " in sql and r.inferred.keys:
        out.append("union-keyed")
    if any(b.startswith("assume:") for b in basis):
        out.append("assumption")
    if any(t.verdict == "proven" for t in r.tests):
        out.append("redundant-unique-test")
    if any(d.verdict in ("coarser", "narrower") for d in r.declared):
        out.append("misdeclared")
    if not r.inferred.keys and not a.joins:
        out.append("unknown-no-join")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--env", action="append", default=[], metavar="K=V")
    ap.add_argument("--include", action="append", default=[], help="model names to include regardless of category")
    args = ap.parse_args()
    env = dict(e.split("=", 1) for e in args.env)
    pa = analyze_manifest(args.manifest, env_vars=env)
    by_id = {r.node.unique_id: r for r in pa.results.values()}
    chosen: dict[str, list[str]] = {}
    buckets: dict[str, list[ModelResult]] = {}
    for r in sorted(pa.models(), key=lambda r: (len(r.sql or ""), r.name)):
        if r.status != "ok" or not r.sql or r.analysis is None:
            continue
        if r.name in args.include:
            chosen.setdefault(r.name, []).append("included")
        if len(r.sql) > MAX_SQL or len(r.sql) < 200:
            continue
        for c in categories(r):
            buckets.setdefault(c, []).append(r)
    for c in sorted(buckets):
        for r in buckets[c][:PER_CATEGORY]:
            chosen.setdefault(r.name, []).append(c)
    out = pathlib.Path(args.out)
    (out / "cases").mkdir(parents=True, exist_ok=True)
    for old in (out / "cases").glob("*.json"):
        old.unlink()
    by_name = {r.name: r for r in pa.models()}
    for name in sorted(chosen):
        r = by_name[name]
        catalog = {}
        for label in sorted(r.analysis.tables):
            up = by_id.get(label)
            if up is not None and up.node.catalog_name:
                catalog[up.node.catalog_name] = up.known.to_spec()
        case = {
            "name": name, "path": r.node.path, "dialect": pa.manifest.adapter_type, "why": sorted(set(chosen[name])),
            "catalog": catalog, "sql": r.sql,
        }  # fmt: skip
        (out / "cases" / f"{name}.json").write_text(json.dumps(case, indent=1, sort_keys=True) + "\n")
    print(f"{len(chosen)} models from {len(buckets)} categories -> {out}/cases")


if __name__ == "__main__":
    main()
