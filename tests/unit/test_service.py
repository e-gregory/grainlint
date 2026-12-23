"""The JSON front door used by the playground (and any editor integration)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from grainlint.service import analyze_json, analyze_request, rules, schema_catalog

EXAMPLES = json.loads((Path(__file__).resolve().parents[2] / "playground" / "src" / "examples.json").read_text())
DDL = EXAMPLES["schema"]


def codes(r):
    return [d["code"] for d in r["diagnostics"] if d["code"] not in ("GL00", "GL01")]


@pytest.mark.parametrize("example", EXAMPLES["examples"], ids=lambda e: e["id"])
def test_playground_examples_say_what_they_claim(example):
    r = analyze_request({"sql": example["sql"], "schema": DDL, "grain": example.get("grain")})
    assert r["ok"]
    assert r["error"] is None
    assert r["schema_error"] is None
    assert r["grain"] == example["expect"]["grain"]
    assert [j["cardinality"] for j in r["joins"]] == example["expect"]["cardinalities"]
    assert codes(r) == example["expect"]["codes"]
    if "severities" in example["expect"]:
        assert [d["severity"] for d in r["diagnostics"] if d["code"] not in ("GL00", "GL01")] == example["expect"][
            "severities"
        ]


def test_schema_pane_ddl_becomes_the_catalog():
    cat, tables, error = schema_catalog(DDL)
    assert error is None
    assert {t["name"]: t["grain"] for t in tables} == {
        "customers": "(customer_id) | (email)?",
        "orders": "(order_id)",
        "order_items": "(order_item_id) | (line_no, order_id)",
        "payments": "(payment_id)",
        "products": "(product_id) | (sku)",
        "events": "(event_id)",
    }
    assert "orders" in cat
    assert "web_sessions" not in cat


def test_declaring_a_table_resolves_an_unknown_join():
    sql = "select o.order_id, s.landing_page from orders o left join web_sessions s on s.customer_id = o.customer_id"
    before = analyze_request({"sql": sql, "schema": DDL})
    assert before["grain"] == "unknown"
    assert codes(before) == ["GL03"]
    assert before["unknown_tables"] == ["web_sessions"]
    more = DDL + "\ncreate table web_sessions (customer_id int primary key, landing_page text);"
    after = analyze_request({"sql": sql, "schema": more})
    assert after["grain"] == "(order_id)"
    assert codes(after) == []
    assert after["unknown_tables"] == []
    assert [j["cardinality"] for j in after["joins"]] == ["many_to_one"]


def test_catalog_dict_and_ddl_combine():
    r = analyze_request({
        "sql": "select o.order_id, f.rate from orders o join fx f on f.day = o.ordered_at",
        "schema": DDL,
        "catalog": {"fx": {"columns": ["day", "rate"], "primary_key": ["day"]}},
    })  # fmt: skip
    assert r["grain"] == "(order_id)"
    assert sorted(r["tables"]) == ["fx", "orders"]


def test_response_shape_for_an_editor():
    r = analyze_request({"sql": EXAMPLES["examples"][1]["sql"], "schema": DDL})
    assert set(r) >= {
        "ok",
        "grain",
        "keys",
        "diagnostics",
        "selects",
        "joins",
        "tables",
        "unknown_tables",
        "ms",
        "version",
    }
    for d in r["diagnostics"]:
        assert d["line"] >= 1
        assert d["col"] >= 1
        assert d["severity"] in ("info", "warning")
    grain = next(d for d in r["diagnostics"] if d["code"] == "GL01")
    assert (grain["line"], grain["col"]) == (1, 1)
    sel = r["selects"][-1]
    assert sel["text"].startswith("grain: (customer_id)")
    assert sel["why"] == ["(customer_id): GROUP BY"]
    json.dumps(r)  # everything is serialisable


@pytest.mark.parametrize(
    "sql",
    [
        "select a from",
        "select (a from t",
        "select 'abc",
        "with x as select 1) select * from x",
        ")))",
        "select * from t where",
    ],
)
def test_half_typed_sql_is_an_error_not_an_exception(sql):
    r = analyze_request({"sql": sql, "schema": DDL})
    assert r["ok"] is False
    assert r["error"]
    assert r["grain"] is None
    assert [d["code"] for d in r["diagnostics"]] == ["GL07"]
    assert "Token" not in r["error"]
    assert "<class" not in r["error"]


def test_parse_error_position_is_reported():
    r = analyze_request({"sql": "select a\nfrom t\nwhere", "schema": ""})
    d = r["diagnostics"][0]
    assert d["kind"] == "error"
    assert d["line"] == 3
    assert r["error"].startswith("incomplete WHERE clause")


def test_broken_schema_is_reported_separately_and_the_query_still_runs():
    r = analyze_request(
        {"sql": "select order_id from orders group by 1", "schema": "create table orders (order_id int primary key"}
    )
    assert r["schema_error"]
    assert r["ok"]
    assert r["grain"] == "(order_id)"
    bad = analyze_request({"sql": "select 1", "catalog": {"t": {"primary_key": 5}}})
    assert bad["schema_error"]
    assert bad["ok"]


def test_empty_buffer():
    r = analyze_request({"sql": "  \n ", "schema": DDL})
    assert r["ok"]
    assert r["empty"]
    assert r["diagnostics"] == []
    assert len(r["schema_tables"]) == 6


def test_strict_mode_drops_assumptions():
    sql = "select md5(cast(order_id as text)) as k, amount from orders"
    assert analyze_request({"sql": sql, "schema": DDL})["grain"] == "(k)"
    assert analyze_request({"sql": sql, "schema": DDL, "strict": True})["grain"] == "unknown"


def test_dialect_is_passed_through():
    sql = "select user_id, ts from events qualify row_number() over (partition by user_id order by ts desc) = 1"
    assert analyze_request({"sql": sql, "schema": DDL, "dialect": "snowflake"})["grain"] == "(user_id)"
    assert analyze_request({"sql": "select 1", "dialect": "no-such-dialect"})["ok"] is False


def test_json_boundary():
    out = json.loads(analyze_json(json.dumps({"sql": "select 1 as one"})))
    assert out["ok"]
    assert out["grain"] == "(single row)"
    assert json.loads(analyze_json("{not json"))["ok"] is False
    assert set(rules()) == {f"GL0{i}" for i in range(9)}


@settings(max_examples=150, deadline=None)
@given(st.text(alphabet=st.sampled_from(list("selctfromwhgupbyjnia.,()*'\"= \n01;-_")), max_size=60))
def test_never_raises_on_keyboard_mash(text):
    r = analyze_request({"sql": text, "schema": text})
    assert isinstance(r["ok"], bool)
    json.dumps(r)


@settings(max_examples=60, deadline=None)
@given(st.integers(min_value=0, max_value=400), st.sampled_from([e["sql"] for e in EXAMPLES["examples"]]))
def test_every_prefix_of_a_query_gets_an_answer(cut, sql):
    """What an editor sends while someone types the query out."""
    r = analyze_request({"sql": sql[:cut], "schema": DDL})
    assert r["ok"] or r["error"]
    for d in r["diagnostics"]:
        assert d["line"] is None or d["line"] <= sql[:cut].count("\n") + 1


# ------------------------------------------------------------------ declared grain
LINES = "select o.order_id, i.line_no, i.qty from orders o join order_items i on i.order_id = o.order_id"


@pytest.mark.parametrize("grain", ["order_id, line_no", ["order_id", "line_no"], [["order_id", "line_no"]], [["customer_id"], ["order_id", "line_no"]]])  # fmt: skip
def test_a_declared_grain_makes_the_fanout_that_produces_it_information(grain):
    r = analyze_request({"sql": LINES, "schema": DDL, "grain": grain})
    (j,) = r["joins"]
    assert (j["cardinality"], j["severity"], j["intent"], j["declared"]) == (
        "one_to_many",
        "info",
        "matches",
        "declared grain",
    )
    (d,) = [d for d in r["diagnostics"] if d["code"] == "GL02"]
    assert (d["severity"], d["intent"]) == ("info", "matches")
    assert {"columns": ["order_id", "line_no"], "proven": True} in r["declared"]
    json.dumps(r)


def test_a_declared_grain_the_fanout_breaks_is_said_so():
    r = analyze_request({"sql": LINES, "schema": DDL, "grain": "order_id"})
    (j,) = r["joins"]
    assert (j["severity"], j["intent"]) == ("warning", "breaks")
    assert "breaks the declared grain (declared grain)" in j["message"]
    assert r["declared"] == [{"columns": ["order_id"], "proven": False}]


@pytest.mark.parametrize("grain", [None, "", "  ", [], 7, {"a": 1}, [[]], "(((", [1, 2]])
def test_no_or_nonsense_declared_grain_is_not_an_error(grain):
    r = analyze_request({"sql": LINES, "schema": DDL, "grain": grain})
    assert r["ok"]
    (j,) = r["joins"]
    assert j["severity"] == "warning"
    assert j["intent"] in (None, "breaks")
    json.dumps(r)
