"""Conservative redundant-test mode.

A unique test is redundant when the SQL already proves it.  The proof usually runs through
upstream models, and for an upstream *table* "its SQL proves a key" is only as good as the
assumption that every row in it was written by that SQL.  A manual insert or a backfill
breaks it silently, and the downstream test is then the only thing that would notice.
``conservative_tests`` counts a test as redundant only when the proof needs no such table:
the model's own SQL, upstream views (which are their SQL), and upstream tests that still run.
"""

from __future__ import annotations

import pytest

from grainlint.cli import main
from grainlint.dbt import analyze_manifest

from .mini import Mini

pytestmark = pytest.mark.dbt
RAW = '"db"."main"."raw_orders"'


def project(upstream: str, tested: bool = False) -> Mini:
    m = Mini()
    m.seed("raw_orders", ["id", "customer_id", "amount"])
    m.model("per_customer", f"select customer_id, sum(amount) as amount from {RAW} group by 1", deps=["raw_orders"],
            materialized=upstream)  # fmt: skip
    m.unique("per_customer", "customer_id")
    if not tested:  # the test exists but is switched off: the only evidence of the key is the SQL
        m.data["nodes"][next(u for u in m.data["nodes"] if u.startswith("test."))]["config"]["enabled"] = False
    m.model("report", 'select customer_id, amount * 2 as double from "db"."main"."per_customer"', deps=["per_customer"])
    m.unique("report", "customer_id")
    return m


def verdict(pa, model="report"):
    (t,) = [t for t in pa.by_name(model).tests if t.verdict != "conditional"]
    return t


def test_by_default_an_upstream_tables_inferred_grain_is_a_proof():
    pa = analyze_manifest(project("table").data)
    assert verdict(pa).verdict == "proven"
    assert verdict(pa).independent is None
    assert [r.name for r, _ in pa.redundant_tests()] == ["report"]
    assert pa.summary()["unique_tests_proven_from_tests_alone"] is None


def test_conservative_mode_does_not_count_a_proof_through_an_upstream_table():
    pa = analyze_manifest(project("table").data, conservative_tests=True)
    t = verdict(pa)
    assert t.verdict == "proven"
    assert t.independent is False
    assert "upstream table" in t.note
    assert pa.redundant_tests() == []
    assert pa.summary()["unique_tests_proven"] == 1
    assert pa.summary()["unique_tests_proven_from_tests_alone"] == 0


def test_an_upstream_test_that_runs_makes_the_proof_independent():
    pa = analyze_manifest(project("table", tested=True).data, conservative_tests=True)
    assert verdict(pa).independent is True
    # per_customer's own test is proven by its own GROUP BY: nothing upstream is needed
    assert verdict(pa, "per_customer").independent is True
    assert sorted(r.name for r, _ in pa.redundant_tests()) == ["per_customer", "report"]


def test_an_upstream_view_is_its_sql():
    pa = analyze_manifest(project("view").data, conservative_tests=True)
    assert verdict(pa).independent is True
    assert [r.name for r, _ in pa.redundant_tests()] == ["report"]


def test_an_upstream_incremental_unique_key_is_a_claim_not_a_test():
    m = Mini()
    m.seed("raw_orders", ["id", "customer_id", "amount"])
    m.model(
        "inc",
        f"select id, customer_id from {RAW}",
        deps=["raw_orders"],
        materialized="incremental",
        config={"unique_key": "id"},
    )
    m.model("report", 'select id from "db"."main"."inc"', deps=["inc"])
    m.unique("report", "id")
    assert verdict(analyze_manifest(m.data)).verdict == "proven"
    pa = analyze_manifest(m.data, conservative_tests=True)
    assert verdict(pa).independent is False
    assert pa.redundant_tests() == []


def test_cli_flag(tmp_path, capsys):
    import json

    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(project("table").data))
    assert main(["dbt", "--manifest", str(path), "--show", "redundant-tests", "--fail-on", "redundant-test"]) == 1
    assert "report: unique (customer_id)" in capsys.readouterr().out
    assert (
        main(
            [
                "dbt",
                "--manifest",
                str(path),
                "--show",
                "redundant-tests",
                "--fail-on",
                "redundant-test",
                "--conservative-tests",
            ]
        )
        == 0
    )
    assert "report: unique" not in capsys.readouterr().out
