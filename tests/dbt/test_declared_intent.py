"""Fan-out joins of a dbt model judged against the grain the model declares.

Every way of declaring a grain counts: ``unique_key``, ``meta``, a contract constraint, a
uniqueness test.  A fan-out that produces the declared grain is intended (information); one
that breaks it stays a warning and says so; a ``GL05`` double count is never excused.
"""

from __future__ import annotations

import pytest

from grainlint.dbt import analyze_manifest
from grainlint.report import project_markdown, project_text

from .mini import Mini

pytestmark = pytest.mark.dbt

ORDERS, ITEMS, PAYMENTS = '"db"."main"."orders"', '"db"."main"."items"', '"db"."main"."payments"'
LINES = f"select o.order_id, i.line_no, i.qty from {ORDERS} o join {ITEMS} i on i.order_id = o.order_id"
PER_ORDER = f"select o.order_id, i.qty from {ORDERS} o join {ITEMS} i on i.order_id = o.order_id"


def shop() -> Mini:
    m = Mini()
    m.source("raw", "orders")
    m.source("raw", "items")
    m.source("raw", "payments")
    m.model("orders", 'select order_id, customer_id, amount from "raw"."raw"."orders"')
    m.unique("orders", "order_id")
    m.model("items", 'select order_id, line_no, qty from "raw"."raw"."items"')
    m.combo("items", ["order_id", "line_no"])
    m.model("payments", 'select payment_id, order_id, amount from "raw"."raw"."payments"')
    m.unique("payments", "payment_id")
    return m


def fanouts(m: Mini, name: str = "lines", **kw):
    r = analyze_manifest(m.data, **kw).by_name(name)
    return [
        (j.severity, j.intent, j.declared) for j in r.joins if j.cardinality in ("one_to_many", "many_to_many", "cross")
    ]


def test_no_declared_grain_no_judgement():
    m = shop()
    m.model("lines", LINES, deps=["orders", "items"])
    assert fanouts(m) == [("warning", None, "")]


DECLARATIONS = [
    ("unique_key in config", {"materialized": "incremental", "config": {"unique_key": ["order_id", "line_no"]}}, None),
    ("unique_key in config", {"config": {"unique_key": ["order_id", "line_no"]}}, None),
    ("meta.grain", {"meta": {"grain": ["order_id", "line_no"]}}, None),
    ("meta.primary_key", {"meta": {"primary_key": ["order_id", "line_no"]}}, None),
    ("meta.unique_key", {"meta": {"unique_key": ["order_id", "line_no"]}}, None),
    ("constraint primary_key", {"constraints": [{"type": "primary_key", "columns": ["order_id", "line_no"]}]}, None),
    ("constraint unique", {"constraints": [{"type": "unique", "columns": ["order_id", "line_no"]}]}, None),
    ("dbt_utils.unique_combination_of_columns test", {}, "combo"),
    ("dbt_constraints.primary_key test", {}, "dbt_constraints"),
]


@pytest.mark.parametrize("source, kw, test", DECLARATIONS, ids=[d[0] + str(i) for i, d in enumerate(DECLARATIONS)])
def test_every_way_of_declaring_the_grain_makes_the_fanout_that_produces_it_intended(source, kw, test):
    m = shop()
    m.model("lines", LINES, deps=["orders", "items"], **kw)
    if test == "combo":
        m.combo("lines", ["order_id", "line_no"])
    elif test == "dbt_constraints":
        m.test("lines", "primary_key", kwargs={"column_names": ["order_id", "line_no"]}, namespace="dbt_constraints")
    pa = analyze_manifest(m.data)
    r = pa.by_name("lines")
    (j,) = r.joins
    assert (j.severity, j.intent, j.declared) == ("info", "matches", source)
    assert j.message.endswith(
        f"intended: the result is one row per (order_id, line_no) (where that is not NULL), the declared grain ({source})"
    )
    assert pa.fanout_joins() == []
    assert pa.summary()["fanouts_matching_declared_grain"] == 1


def test_a_unique_test_on_a_surrogate_key_declares_the_grain_too():
    m = shop()
    m.model("lines", f"select md5(o.order_id || '-' || i.line_no) as line_key, i.qty from {ORDERS} o "
                     f"join {ITEMS} i on i.order_id = o.order_id", deps=["orders", "items"])  # fmt: skip
    m.unique("lines", "line_key")
    assert fanouts(m) == [("info", "matches", "unique test")]
    # the assumptions that proof needs are off in strict mode: nothing is proven, nothing is intended
    from grainlint.analyzer import Options

    assert fanouts(m, options=Options.strict()) == [("warning", None, "")]


def test_a_warn_only_test_still_declares_what_is_meant_and_a_filtered_one_does_not():
    m = shop()
    m.model("lines", LINES, deps=["orders", "items"])
    m.combo("lines", ["order_id", "line_no"], severity="warn")
    assert fanouts(m) == [("info", "matches", "dbt_utils.unique_combination_of_columns test")]
    m = shop()
    m.model("lines", LINES, deps=["orders", "items"])
    m.combo("lines", ["order_id", "line_no"], where="qty > 0")
    assert fanouts(m) == [("warning", None, "")]


def test_a_test_does_not_prove_itself():
    # the declared key has to follow from the SQL: here nothing says the join's rows are one per order
    m = shop()
    m.model("lines", PER_ORDER, deps=["orders", "items"])
    m.unique("lines", "order_id")
    pa = analyze_manifest(m.data)
    r = pa.by_name("lines")
    assert r.grain == "(order_id)"  # the test is a fact for the models downstream ...
    (j,) = r.joins
    assert (j.severity, j.intent, j.declared) == ("warning", "breaks", "unique test")  # ... and a claim here
    assert "this breaks the declared grain (unique test): (order_id) identifies one row of o" in j.message
    assert [x.name for x, _ in pa.fanout_joins()] == ["lines"]
    assert pa.summary()["fanouts_breaking_declared_grain"] == 1


def test_a_unique_key_the_join_breaks_stays_a_warning_and_the_declared_check_reports_it():
    m = shop()
    m.model("lines", PER_ORDER, deps=["orders", "items"], materialized="incremental", config={"unique_key": "order_id"})
    pa = analyze_manifest(m.data)
    r = pa.by_name("lines")
    (j,) = r.joins
    assert (j.severity, j.intent, j.declared) == ("warning", "breaks", "unique_key in config")
    (d,) = r.declared
    assert (d.source, d.verdict) == ("unique_key", "unproven")
    assert "1 fan-out join(s)" in d.detail


def test_a_fanout_that_a_group_by_collapses_is_not_intended_by_the_grain_the_group_by_gives():
    m = shop()
    m.model("per_order", f"with j as ({PER_ORDER}) select order_id, sum(qty) as qty from j group by order_id",
            deps=["orders", "items"], config={"unique_key": "order_id"})  # fmt: skip
    r = analyze_manifest(m.data).by_name("per_order")
    assert [d.verdict for d in r.declared] == ["proven"]
    assert fanouts(m, "per_order") == [("warning", None, "")]


def test_a_double_count_is_never_excused_by_a_declared_grain():
    m = shop()
    m.model("per_order", f"select o.order_id, sum(o.amount) as amount from {ORDERS} o "
                         f"join {ITEMS} i on i.order_id = o.order_id group by o.order_id",
            deps=["orders", "items"], config={"unique_key": "order_id"}, meta={"grain": "order_id"})  # fmt: skip
    pa = analyze_manifest(m.data)
    assert len(pa.double_counts()) == 1
    assert fanouts(m, "per_order") == [("warning", None, "")]


def test_only_the_join_that_breaks_the_declared_grain_is_blamed():
    m = shop()
    m.model("lines", f"select o.order_id, i.line_no, p.amount from {ORDERS} o join {ITEMS} i on i.order_id = o.order_id "
                     f"join {PAYMENTS} p on p.order_id = o.order_id",
            deps=["orders", "items", "payments"], meta={"grain": ["order_id", "line_no"]})  # fmt: skip
    assert fanouts(m) == [("warning", None, ""), ("warning", "breaks", "meta.grain")]


def test_an_incremental_model_must_prove_the_grain_in_both_branches():
    raw = ("select o.order_id, i.line_no, i.qty from {{ ref('orders') }} o join {{ ref('items') }} i "
           "on i.order_id = o.order_id")  # fmt: skip
    m = shop()
    m.model("lines", raw + "{% if is_incremental() %} where i.qty > 0{% endif %}", deps=["orders", "items"], compiled=False,
            materialized="incremental", config={"unique_key": ["order_id", "line_no"]})  # fmt: skip
    assert fanouts(m) == [("info", "matches", "unique_key in config")]
    # the incremental branch reads something else, whose rows nothing is known about
    m = shop()
    m.model("lines", "{% if is_incremental() %}select order_id, line_no, qty from {{ source('raw', 'items') }}"
                     "{% else %}" + raw + "{% endif %}", deps=["orders", "items"], compiled=False,
            materialized="incremental", config={"unique_key": ["order_id", "line_no"]})  # fmt: skip
    assert fanouts(m) == [("warning", None, "")]


def test_the_reports_count_them():
    m = shop()
    m.model("lines", LINES, deps=["orders", "items"], meta={"grain": ["order_id", "line_no"]})
    m.model("broken", PER_ORDER, deps=["orders", "items"], meta={"grain": "order_id"})
    pa = analyze_manifest(m.data)
    text = project_text(pa)
    assert (
        "fan-outs judged against the declared grain: 1 produce it (intended, reported as information), 1 break it"
        in text
    )
    md = project_markdown(pa)
    assert "| ... producing the declared grain (intended) | 1 |" in md
    assert "| ... breaking the declared grain | 1 |" in md
    assert "this breaks the declared grain (meta.grain)" in md
    assert "intended: the result" not in md  # an intended fan-out is not listed as a finding
    joins = {n["name"]: n["joins"] for n in pa.to_dict()["nodes"] if n["joins"]}
    assert [(j["intent"], j["severity"]) for j in joins["lines"]] == [("matches", "info")]
    assert [(j["intent"], j["severity"]) for j in joins["broken"]] == [("breaks", "warning")]
    # a project that declares nothing reads as before
    assert "judged against" not in project_text(analyze_manifest(shop().data))
