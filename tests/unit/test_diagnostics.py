"""Unit tests for the diagnostics layer shared by the CLI, the SQLFluff plugin and the playground."""

from __future__ import annotations

import pytest

from grainlint import Analyzer, Catalog
from grainlint.analyzer import CARD_LABEL, JoinInfo
from grainlint.diagnostics import (
    _JOIN_CODE,
    RULES,
    Diagnostic,
    annotate,
    diagnostics,
    grain_text,
    join_diagnostic,
    key_explanations,
)
from grainlint.sqlparse import parse_one
from tests.conftest import SHOP

CAT = Catalog.from_dict(SHOP)


def run(sql: str, **kw):
    return Analyzer(CAT, None, **kw).analyze(sql)


def codes(sql: str, **kw) -> list[str]:
    return [d.code for d in diagnostics(run(sql), **kw)]


FANOUT = """select o.order_id, sum(o.amount) as total
from orders o
join order_items i on i.order_id = o.order_id
group by 1"""


def test_every_cardinality_has_a_rule_and_a_label():
    assert set(_JOIN_CODE) == set(CARD_LABEL)
    assert set(_JOIN_CODE.values()) <= set(RULES)
    assert sorted(RULES) == [f"GL0{i}" for i in range(9)]


def test_diagnostic_format_is_path_line_col_code_message():
    d = Diagnostic("GL02", "warning", "fan-out", 3, 7)
    assert d.format("models/a.sql") == "models/a.sql:3:7: GL02 fan-out"
    assert Diagnostic("GL01", "info", "grain: (a)").format() == "<sql>:0:0: GL01 grain: (a)"
    assert d.to_dict()["code"] == "GL02"
    assert d.to_dict()["line"] == 3


def test_grain_diagnostic_points_at_the_select_keyword():
    sql = "\n  select order_id, amount from orders"
    (d,) = diagnostics(run(sql))
    assert (d.code, d.severity, d.kind) == ("GL01", "info", "grain")
    assert (d.line, d.col) == (2, 3)
    assert sql[d.start : d.end + 1] == "select"
    assert d.message.startswith("grain: (order_id)")
    assert "declared:orders" in d.message


def test_fanout_and_double_counting_are_warnings_in_position_order():
    ds = diagnostics(run(FANOUT))
    assert [(d.code, d.severity, d.line) for d in ds] == [
        ("GL01", "info", 1),
        ("GL05", "warning", 1),
        ("GL02", "warning", 3),
    ]
    assert ds == sorted(ds, key=lambda d: (d.line, d.col, d.code))
    assert ds[2].message.startswith("fan-out join: i (order_items) is not unique on (i.order_id)")
    assert "amount" in ds[1].message


def test_safe_joins_are_reported_only_when_verbose():
    sql = "select o.order_id, c.name from orders o join customers c on c.customer_id = o.customer_id"
    assert codes(sql) == ["GL01"]
    assert codes(sql, verbose=True) == ["GL01", "GL00"]


@pytest.mark.parametrize(
    "sql, code, severity",
    [
        ("select * from orders o join payments p on p.order_id = o.order_id", "GL02", "warning"),
        ("select * from orders o cross join customers c", "GL02", "warning"),
        ("select * from orders o join events e on e.user_id = o.customer_id", "GL03", "warning"),
        ("select * from customers c join products p on p.sku = c.email", "GL04", "info"),
        (
            "select * from events e join users_scd s on s.user_id = e.user_id and e.ts >= s.valid_from and e.ts < s.valid_to",
            "GL06",
            "info",
        ),
    ],
)
def test_join_rules(sql, code, severity):
    ds = [d for d in diagnostics(run(sql)) if d.kind == "join"]
    assert [(d.code, d.severity) for d in ds] == [(code, severity)]
    assert sql[ds[0].start :].lower().startswith(("join", "cross"))


def test_cte_grains_are_named_and_subqueries_are_opt_in():
    sql = """with per_customer as (
  select customer_id, count(*) as n from orders group by customer_id
)
select * from per_customer where n > (select avg(amount) from orders)"""
    a = run(sql)
    msgs = [d.message for d in diagnostics(a)]
    assert msgs[0].startswith("grain of per_customer: (customer_id)")
    assert msgs[1].startswith("grain: (customer_id)")
    assert len(msgs) == 2
    more = diagnostics(a, subqueries=True)
    assert len(more) == 3
    assert any("(single row)" in d.message for d in more)


def test_unknown_grain_text():
    (d,) = diagnostics(run("select user_id, type from events"))
    assert d.message == "grain: unknown (no unique key can be proven)"


def test_assumptions_are_spelled_out():
    a = run("select md5(order_id) as k, amount from orders")
    (d,) = diagnostics(a)
    assert "(k)" in d.message
    assert "assuming hash keeps values distinct" in d.message
    assert key_explanations(a.selects[-1]) == ["(k): declared:orders; assuming hash keeps values distinct"]
    assert grain_text(a.selects[-1], why=False) == "grain: (k)"


def test_parse_error_becomes_a_single_located_diagnostic():
    a = run("select a,\nfrom orders where")
    (d,) = diagnostics(a)
    assert (d.code, d.severity, d.kind) == ("GL07", "warning", "error")
    assert d.message.startswith("not analysed: ")
    assert d.line == 2


def test_limitations_are_informational():
    ds = diagnostics(run("select o.nope from orders o"))
    assert [(d.code, d.severity) for d in ds if d.kind == "issue"] == [("GL07", "info")]


def test_join_diagnostic_downgrades_by_severity_only_for_fanout_codes():
    def j(card, sev):
        return JoinInfo("inner", card, "a", "b", "b", [], None, None, "", "", "msg", sev, "final", 0, 3, 1, 1)

    assert join_diagnostic(j("one_to_many", "warning")).severity == "warning"
    assert join_diagnostic(j("one_to_many", "info")).severity == "info"
    assert join_diagnostic(j("one_to_one", "warning")).severity == "info"
    assert join_diagnostic(j("mystery", "warning")).code == "GL03"


# ------------------------------------------------------------------ annotate
def test_annotate_inserts_comment_lines_and_keeps_the_sql_valid():
    out = annotate(FANOUT, run(FANOUT))
    lines = out.split("\n")
    assert lines[0].startswith("-- grain: (order_id)")
    assert lines[1].startswith("-- !! GL05 ")
    assert lines[2] == FANOUT.split("\n", maxsplit=1)[0]
    assert any(x.startswith("-- !! GL02 ") for x in lines)
    assert [x for x in lines if not x.lstrip().startswith("--")] == FANOUT.split("\n")
    parse_one(out)  # comments only: still parses


def test_annotate_matches_indentation_and_is_stable_when_reapplied_to_the_original():
    sql = "with a as (\n    select order_id from orders\n)\n    select *\n    from a\n    join payments p on p.order_id = a.order_id"
    out = annotate(sql, run(sql)).split("\n")
    assert out[0].startswith("-- grain of a: (order_id)"), "a CTE is annotated where it is named"
    assert out[4].startswith("    -- grain: (payment_id)")
    assert out[7].startswith("    -- !! GL02 ")
    text = "\n".join(out)
    assert annotate(sql, run(sql)) == text
    assert run(text).rel.describe() == run(sql).rel.describe()


# ------------------------------------------------------------------ severity
def test_a_single_row_relation_attached_to_every_row_is_information():
    # regression: this join used to be given the severity "jinfo", which the JSON output and the playground showed
    a = run("select o.*, t.total from (select sum(amount) as total from orders) t join orders o on o.amount <= t.total")
    [j] = a.joins
    assert (j.cardinality, j.severity, j.fans_out) == ("one_to_many", "info", False)
    assert j.to_dict()["severity"] == "info"


@pytest.mark.parametrize("sql", [FANOUT, "select * from orders o cross join customers c", "select * from nowhere a join other b on a.x = b.x"])  # fmt: skip
def test_every_severity_is_info_or_warning(sql):
    a = run(sql)
    assert {j.severity for j in a.joins} | {i.severity for i in a.issues} <= {"info", "warning"}
    assert {d.severity for d in diagnostics(a, verbose=True)} <= {"info", "warning"}
