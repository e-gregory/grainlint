"""Corpus tests: real dbt models, analysed without the project around them.

``gitlab/cases`` holds 98 models of GitLab's public analytics project (see
``gitlab/README.md`` for origin and licence) with the grain of every relation
each one reads.  Two kinds of test run over them:

*golden*
    The grain, every join's cardinality and every double-counting finding
    must equal ``gitlab/expected.json``.  A change in any of them is either a
    regression or an improvement, and has to be looked at before the file is
    regenerated with ``GRAINLINT_UPDATE_GOLDEN=1 pytest tests/corpus``.

*metamorphic*
    Real SQL has no oracle, but rewrites that cannot change the answer do:
    wrapping the query, prefixing a comment, forgetting what is known about
    upstream tables.  These relations must hold for every model.
"""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from grainlint import Analyzer, Catalog, Options
from grainlint.props import ALL
from grainlint.service import analyze_request

pytestmark = pytest.mark.corpus

HERE = pathlib.Path(__file__).resolve().parent / "gitlab"
CASES = {p.stem: json.loads(p.read_text()) for p in sorted((HERE / "cases").glob("*.json"))}
EXPECTED = HERE / "expected.json"
UPDATE = bool(os.environ.get("GRAINLINT_UPDATE_GOLDEN"))
OPTIONS = Options(timeout=30)


def observed(case: dict) -> dict:
    """What the playground shows when this model is opened in the editor."""
    r = analyze_request({"sql": case["sql"], "catalog": case["catalog"], "dialect": case["dialect"], "timeout": 30})
    assert r["ok"], r["error"]
    return {
        "grain": r["grain"],
        "joins": [
            [j["line"], j["cardinality"]] for j in sorted(r["joins"], key=lambda j: (j["line"] or 0, j["start"] or 0))
        ],
        "double_counting": sorted(d["line"] for d in r["diagnostics"] if d["code"] == "GL05"),
        "unknown_tables": sorted(r["unknown_tables"]),
    }


def analyzer(case: dict, catalog: dict | None = None) -> Analyzer:
    return Analyzer(Catalog.from_dict(case["catalog"] if catalog is None else catalog), case["dialect"], OPTIONS)


def test_corpus_is_present_and_varied():
    assert len(CASES) >= 90
    why = {w for c in CASES.values() for w in c["why"]}
    assert {"double-counting", "join-unknown", "join-one_to_one", "join-many_to_many", "dedupe-row-number",
            "union-keyed", "redundant-unique-test", "misdeclared"} <= why  # fmt: skip
    assert {c["dialect"] for c in CASES.values()} == {"snowflake"}


def test_golden_file_matches_the_cases():
    if UPDATE:
        EXPECTED.write_text(json.dumps({n: observed(c) for n, c in CASES.items()}, indent=1, sort_keys=True) + "\n")
    assert sorted(json.loads(EXPECTED.read_text())) == sorted(CASES)


@pytest.mark.parametrize("name", list(CASES))
def test_golden(name):
    want = json.loads(EXPECTED.read_text())[name]
    assert observed(CASES[name]) == want


@pytest.mark.parametrize("name", list(CASES))
def test_metamorphic(name):
    case = CASES[name]
    sql = case["sql"].rstrip().rstrip(";")
    an = analyzer(case)
    a = an.analyze(sql)
    assert a.error is None
    grain = a.grain
    joins = [(j.line, j.cardinality) for j in a.joins]

    # the same input gives the same output
    again = an.analyze(sql)
    assert (again.grain, [(j.line, j.cardinality) for j in again.joins]) == (grain, joins)

    # a query wrapped in a subquery or a CTE has the same grain
    for wrapped in (f"select * from (\n{sql}\n) as wrapped_", f"with wrapped_ as (\n{sql}\n) select * from wrapped_"):
        w = an.analyze(wrapped)
        assert w.error is None, w.error
        assert w.grain == grain

    # a leading comment moves every finding down one line and changes nothing else
    c = an.analyze("-- note\n" + sql)
    assert c.grain == grain
    assert [(j.line, j.cardinality) for j in c.joins] == [((line or 0) + 1, card) for line, card in joins]

    # knowing nothing about the upstream tables can only prove less
    blind = analyzer(case, {}).analyze(sql)
    assert blind.error is None
    for k in blind.rel.keys:
        if ALL in k.cols:
            continue
        status = a.rel.key_status(k.cols)
        assert status is not None, f"{sorted(k.cols)} is proven without the catalog but not with it"
        assert status[0] == "strict" or not k.strict

    # LIMIT 1 is a single row; DISTINCT keeps every key and always has one when the columns are known
    one = an.analyze(f"select * from (\n{sql}\n) as wrapped_ limit 1")
    assert one.rel.single_row
    d = an.analyze(f"select distinct * from (\n{sql}\n) as wrapped_")
    assert d.rel.keys or d.rel.open
    for k in a.rel.keys:
        if ALL not in k.cols:
            status = d.rel.key_status(k.cols)
            assert status is not None
            assert status[0] == "strict" or not k.strict


def test_double_counting_findings_point_at_an_aggregate():
    hits = 0
    for case in CASES.values():
        r = analyze_request({"sql": case["sql"], "catalog": case["catalog"], "dialect": case["dialect"]})
        lines = case["sql"].split("\n")
        for d in r["diagnostics"]:
            if d["code"] == "GL05":
                hits += 1
                text = " ".join(lines[d["line"] - 1 : d["line"] + 2]).lower()
                assert "sum(" in text or "avg(" in text or "count(" in text, (case["name"], d["line"], text[:80])
    assert hits >= 10
