"""``trust_documented_grain``: a grain written in ``meta`` is a fact downstream, and never a reason to drop a test."""

from __future__ import annotations

import json
from typing import Any

import pytest

from grainlint.cli import main
from grainlint.dbt import analyze_manifest
from grainlint.report import project_markdown, project_text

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


def last_test(m: Mini, model: str):
    """The verdict of ``model``'s test with and without the flag; the flag may never make one redundant."""
    off, on = analyze_manifest(m.data), trusted(m)
    names = [{(r.name, t.test.unique_id) for r, t in pa.redundant_tests()} for pa in (off, on)]
    assert names[1] <= names[0]
    return [pa.by_name(model).tests[-1].verdict for pa in (off, on)]


def rel(name: str) -> str:
    return f'"db"."main"."{name}"'


def test_claim_through_a_left_join():
    m = Mini()
    m.seed("p", ["order_id", "line_id"])
    m.seed("a", ["order_id", "customer"])
    m.data["nodes"][m.uid("a")]["meta"] = {"grain": ["order_id"]}
    m.not_null("a", "order_id")
    m.model("j", f"select x.order_id, x.line_id, y.customer from {rel('p')} x left join {rel('a')} y "
                 "on x.order_id = y.order_id", deps=["p", "a"])  # fmt: skip
    m.combo("j", ["customer", "line_id"])
    m.model("k", f"select order_id, line_id, customer from {rel('j')}", deps=["j"])
    m.combo("k", ["order_id", "line_id"])
    assert last_test(m, "k") == ["unproven", "declared"]


def test_claim_through_a_self_join():
    m = Mini()
    m.seed("a", ["line_id", "order_id", "amount"])
    m.data["nodes"][m.uid("a")]["meta"] = {"grain": ["order_id"]}
    m.unique("a", "line_id")
    m.not_null("a", "line_id")
    m.not_null("a", "order_id")
    m.model("b", f"select x.line_id, x.order_id, y.amount from {rel('a')} x join {rel('a')} y on x.line_id = y.line_id",
            deps=["a"])  # fmt: skip
    m.unique("b", "order_id")
    assert last_test(m, "b") == ["unproven", "declared"]


def test_claim_through_rank():
    m = Mini()
    m.seed("a", ["customer", "order_id"])
    m.data["nodes"][m.uid("a")]["meta"] = {"grain": ["customer", "order_id"]}
    m.not_null("a", "customer")
    m.not_null("a", "order_id")
    m.model("b", f"select customer, order_id from {rel('a')} "
                 "qualify rank() over (partition by customer order by order_id) = 1", deps=["a"])  # fmt: skip
    m.unique("b", "customer")
    assert last_test(m, "b") == ["unproven", "declared"]


def test_claim_through_a_full_join():
    m = Mini()
    for name in ("a", "b"):
        m.seed(name, ["id", "order_id"])
        m.data["nodes"][m.uid(name)]["meta"] = {"grain": ["order_id"]}
        m.unique(name, "id")
        m.not_null(name, "order_id")
    m.model("k", f"select coalesce(x.order_id, y.order_id) as order_id from {rel('a')} x full join {rel('b')} y "
                 "on x.order_id = y.order_id", deps=["a", "b"])  # fmt: skip
    m.unique("k", "order_id")
    assert last_test(m, "k") == ["unproven", "declared"]


def test_claim_used_only_by_the_incremental_branch():
    m = Mini()
    m.seed("t", ["order_id"])
    m.seed("u", ["order_id"])
    m.unique("t", "order_id")
    m.data["nodes"][m.uid("u")]["meta"] = {"grain": ["order_id"]}
    sql = f"select order_id from {{% if is_incremental() %}}{rel('u')}{{% else %}}{rel('t')}{{% endif %}}"
    m.model("inc", sql, deps=["t", "u"], compiled=False, materialized="incremental", config={"unique_key": "order_id"})
    m.unique("inc", "order_id")
    off, on = last_test(m, "inc")
    assert (off, on) == ("declared", "declared")


def test_a_test_proven_without_the_claim_stays_redundant():
    m = project({"grain": ["order_id"]}, f"select order_id, customer, sum(amount) amount from {RAW} group by 1, 2")
    m.not_null("orders", "order_id")
    m.model("both", f"select order_id, customer from {ORDERS}", deps=["orders"])
    m.combo("both", ["order_id", "customer"])
    assert last_test(m, "both") == ["proven", "proven"]


def test_trusting_a_claim_raises_no_finding_about_another_one():
    m = project({"grain": ["order_id"]})
    m.not_null("orders", "order_id")
    m.model(
        "wide", f"select order_id, customer from {ORDERS}", deps=["orders"], meta={"grain": ["order_id", "customer"]}
    )
    m.combo("wide", ["order_id", "customer"])
    off, on = analyze_manifest(m.data), trusted(m)
    assert on.declared_issues() == off.declared_issues() == []
    assert on.by_name("wide").tests[0].narrower is None


def test_a_snapshot_repeats_its_documented_key_once_per_version():
    m = project(None)
    m.unique("orders", "order_id")
    m.model("snap", f"select * from {ORDERS}", deps=["orders"], kind="snapshot", materialized="snapshot",
            config={"unique_key": "order_id"}, meta={"primary_key": "order_id"})  # fmt: skip
    m.model("uses", f"select o.order_id from {ORDERS} o join {rel('snap')} s on s.order_id = o.order_id",
            deps=["orders", "snap"])  # fmt: skip
    pa = trusted(m)
    assert [j.cardinality for j in pa.by_name("uses").joins] == ["one_to_many"]
    assert "a snapshot repeats it once per version" in pa.by_name("snap").notes[0]


def test_a_yaml_column_the_query_does_not_return_is_not_a_key():
    m = project({"primary_key": "region"}, f"select order_id from {RAW}", columns=["order_id", "region"])
    assert trusted(m).by_name("orders").grain == "unknown"


def orders_and_lines() -> Mini:
    m = Mini()
    m.seed("o", ["order_id", "amount"])
    m.seed("l", ["line_id", "order_id"])
    m.unique("l", "line_id")
    m.not_null("l", "line_id")
    return m


def test_a_claim_the_models_own_join_breaks_is_not_trusted():
    m = orders_and_lines()
    m.unique("o", "order_id")
    m.not_null("o", "order_id")
    m.model("wide", f"select o.order_id, l.line_id from {rel('o')} o join {rel('l')} l on o.order_id = l.order_id",
            deps=["o", "l"], meta={"grain": ["order_id"]})  # fmt: skip
    m.model("rev", f"select sum(o.amount) t from {rel('o')} o join {rel('wide')} w on o.order_id = w.order_id",
            deps=["o", "wide"])  # fmt: skip
    off, on = analyze_manifest(m.data), trusted(m)
    assert [len(pa.double_counts()) for pa in (off, on)] == [1, 1]
    assert on.by_name("wide").grain == off.by_name("wide").grain
    line = "wide: meta.grain (order_id) not used: a fan-out join in the model can repeat it"
    assert line in project_text(on)
    assert line in project_markdown(on)
    assert "not trusted" not in project_text(off)


def test_a_claim_can_show_that_a_join_breaks_a_declared_grain():
    m = orders_and_lines()
    m.data["nodes"][m.uid("o")]["meta"] = {"grain": ["order_id"]}
    m.model("j", f"select o.order_id from {rel('o')} o join {rel('l')} l on o.order_id = l.order_id", deps=["o", "l"])
    m.unique("j", "order_id")
    off, on = analyze_manifest(m.data), trusted(m)
    assert [[j.intent for j in pa.by_name("j").joins] for pa in (off, on)] == [[None], ["breaks"]]
    assert on.declared_issues() == off.declared_issues()


def test_a_declared_verdict_keeps_what_else_is_known_about_the_test():
    m = Mini()
    m.seed("a", ["x", "y"])
    m.unique("a", "x")
    m.not_null("a", "y")
    m.data["nodes"][m.uid("a")]["meta"] = {"grain": ["y"]}
    m.model("b", f"select x, y from {rel('a')}", deps=["a"])
    m.combo("b", ["x", "y"], severity="warn")
    (t,) = trusted(m).by_name("b").tests
    assert (t.verdict, t.narrower) == ("declared", ("x",))
    assert "warn-only" in t.note


@pytest.mark.parametrize("how", ["test", "unique_key"])
def test_a_note_that_repeats_a_known_key_is_not_reported(how):
    m = orders_and_lines()
    m.unique("o", "order_id")
    kw: dict[str, Any] = (
        {"materialized": "incremental", "config": {"unique_key": "order_id"}} if how == "unique_key" else {}
    )
    m.model("w", f"select o.order_id, l.line_id from {rel('o')} o join {rel('l')} l on o.order_id = l.order_id",
            deps=["o", "l"], meta={"grain": ["order_id"]}, **kw)  # fmt: skip
    if how == "test":
        m.unique("w", "order_id")
    off, on = analyze_manifest(m.data), trusted(m)
    assert on.by_name("w").unused_grains == []
    assert on.by_name("w").grain == off.by_name("w").grain
