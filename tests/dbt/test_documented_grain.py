"""``trust_documented_grain``: a grain written in ``meta`` is a fact downstream, and never a reason to drop a test."""

from __future__ import annotations

import json

import pytest

from grainlint.cli import main
from grainlint.dbt import analyze_manifest

from .mini import Mini

pytestmark = pytest.mark.dbt

RAW = '"raw"."shop"."orders"'
ORDERS = '"db"."main"."orders"'
JOIN = f"select l.line_id, o.amount from {RAW} l join {ORDERS} o on l.order_id = o.order_id"


def project(meta: dict | None, sql: str = f"select order_id, customer, amount from {RAW}", **kw) -> Mini:
    m = Mini()
    m.source("shop", "orders", ["order_id", "line_id", "customer", "amount"])
    m.model("orders", sql, meta=meta, **kw)
    m.model("report", f"select order_id, amount * 2 as double from {ORDERS}", deps=["orders"])
    m.model("joined", JOIN, deps=["orders"])
    return m


def trusted(m: Mini, **kw):
    return analyze_manifest(m.data, trust_documented_grain=True, **kw)


@pytest.mark.parametrize("key", ["grain", "primary_key", "unique_key"])
@pytest.mark.parametrize("value", ["order_id", ["order_id"], ["ORDER_ID"]])
def test_a_documented_grain_reaches_downstream_models_only_when_trusted(key, value):
    m = project({key: value})
    off, on = analyze_manifest(m.data), trusted(m)
    assert [off.by_name(n).grain for n in ("orders", "report")] == ["unknown", "unknown"]
    assert [j.cardinality for j in off.by_name("joined").joins] == ["unknown"]
    assert [on.by_name(n).grain for n in ("orders", "report")] == ["(order_id)?", "(order_id)?"]
    assert on.by_name("orders").grain_origin == "declared"
    assert [j.cardinality for j in on.by_name("joined").joins] == ["many_to_one"]


def test_a_not_null_test_makes_the_documented_key_strict():
    m = project({"grain": ["order_id"]})
    m.not_null("orders", "order_id")
    assert trusted(m).by_name("report").grain == "(order_id)"


@pytest.mark.parametrize(
    "grain", ["one row per order", "customer_name", "daily", ["order_id", "day of order"], {"a": 1}, 3, []]
)
def test_prose_and_unknown_columns_are_not_facts(grain):
    assert trusted(project({"grain": grain})).by_name("report").grain == "unknown"


def test_a_column_the_model_does_not_have_is_noted():
    r = trusted(project({"primary_key": ["order_id", "region"]})).by_name("orders")
    assert r.grain == "unknown"
    assert r.notes == ["meta.primary_key (order_id, region) not used: no column region is known"]


def test_sources_and_seeds_are_covered():
    m = project(None)
    m.data["sources"]["source.p.shop.orders"]["meta"] = {"primary_key": "order_id"}
    m.data["nodes"][m.seed("days", ["day"])]["meta"] = {"grain": "day"}
    pa = trusted(m)
    assert pa.by_name("report").grain == "(order_id)?"
    assert pa.by_name("days").grain == "(day)?"


def test_undocumented_columns_a_key_list_is_trusted_but_a_bare_word_is_not():
    m = Mini()
    m.source("shop", "orders")
    m.model("report", f"select order_id from {RAW}")
    meta = m.data["sources"][m.uid("orders")]
    for value, grain in (({"primary_key": "order_id"}, "(order_id)?"), ({"grain": ["order_id"]}, "(order_id)?"),
                         ({"grain": "order_id"}, "unknown")):  # fmt: skip
        meta["meta"] = value
        assert trusted(m).by_name("report").grain == grain


def test_the_claim_is_still_checked():
    m = project({"grain": ["order_id"]}, f"select order_id, customer, sum(amount) amount from {RAW} group by 1, 2")
    pa = trusted(m)
    assert [(r.name, d.source, d.verdict) for r, d in pa.declared_issues()] == [("orders", "meta.grain", "coarser")]


@pytest.mark.parametrize("conservative", [False, True])
def test_no_test_becomes_redundant_because_of_documentation(conservative):
    m = project({"grain": ["order_id"]})
    m.unique("report", "order_id")
    pa = trusted(m, conservative_tests=conservative)
    (t,) = pa.by_name("report").tests
    assert t.verdict == "declared"
    assert t.assumptions == ["meta:orders(order_id)"]
    assert pa.redundant_tests() == []


def test_the_models_own_test_still_does_the_real_work():
    m = project({"grain": ["order_id"]})
    m.unique("orders", "order_id")
    m.unique("report", "order_id")
    pa = trusted(m)
    assert [t.verdict for t in pa.by_name("orders").tests] == ["unproven"]
    # the key rests on the test that checks it, not on the documentation
    (t,) = pa.by_name("report").tests
    assert (t.verdict, t.basis) == ("proven", ["test:orders(order_id)"])


def test_conservative_mode_does_not_rest_on_documented_sources():
    m = project(None)
    m.data["sources"]["source.p.shop.orders"]["meta"] = {"primary_key": "order_id"}
    m.unique("report", "order_id")
    pa = trusted(m, conservative_tests=True)
    assert [t.verdict for t in pa.by_name("report").tests] == ["declared"]
    assert pa.redundant_tests() == []


def test_append_only_table_keeps_its_documented_grain():
    m = project({"grain": ["order_id"]}, materialized="incremental", config={"incremental_strategy": "append"})
    assert trusted(m).by_name("report").grain == "(order_id)?"


def test_cli_flag(tmp_path, capsys):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(project({"grain": ["order_id"]}).data))
    args = ["dbt", "--manifest", str(path), "--show", "grain"]
    main(args)
    assert "report: unknown" in capsys.readouterr().out
    main([*args, "--trust-documented-grain"])
    assert "report: (order_id)?  [inferred]" in capsys.readouterr().out
