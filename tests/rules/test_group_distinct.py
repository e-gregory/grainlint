"""Rules GROUP, AGG, DISTINCT: the grouping terms become a strict key."""

import pytest

J = "from orders o join customers c on c.customer_id = o.customer_id"

CASES = [
    ("select customer_id, count(*) n from orders group by customer_id", "(customer_id)"),
    ("select customer_id, status, count(*) n from orders group by 1, 2", "(customer_id, status)"),
    ("select customer_id, status, count(*) n from orders group by customer_id, status", "(customer_id, status)"),
    # an aggregate without GROUP BY returns exactly one row
    ("select count(*) n from orders", "(single row)"),
    ("select max(amount) hi, min(amount) lo from orders", "(single row)"),
    ("select count(*) n from events", "(single row)"),
    # grouping by an expression: the projected expression is the key
    ("select date_trunc('day', created_at) as day, count(*) n from orders group by 1", "(day)"),
    (
        "select date_trunc('day', created_at) as day, count(*) n from orders group by date_trunc('day', created_at)",
        "(day)",
    ),
    (
        "select customer_id, date_trunc('day', created_at) as day, sum(amount) from orders group by 1, 2",
        "(customer_id, day)",
    ),
    # a grouping column that is not projected: the key is lost
    ("select count(*) n from orders group by customer_id", "unknown"),
    ("select customer_id, count(*) n from orders group by customer_id, status", "unknown"),
    # grouping by a key plus columns it determines keeps the smaller key
    ("select order_id, customer_id, sum(amount) s from orders group by 1, 2", "(order_id)"),
    (f"select c.customer_id, c.name, c.region, count(*) n {J} group by 1, 2, 3", "(customer_id)"),
    (f"select o.customer_id, c.name, count(*) n {J} group by 1, 2", "(customer_id)"),
    (f"select c.name, count(*) n {J} group by 1", "(name)"),
    # email is UNIQUE but nullable: it identifies the group wherever it is not NULL
    (f"select c.email, c.name, count(*) n {J} group by 1, 2", "(email, name) | (email)?"),
    # GROUP BY ALL groups by every non-aggregate select item
    ("select customer_id, status, count(*) n from orders group by all", "(customer_id, status)"),
    # ... including every column a star expands to: the rows of SELECT DISTINCT, never a single row
    ("select * from orders group by all", "(order_id)"),
    ("select o.* from orders o group by all", "(order_id)"),
    ("select * from some_unknown_table group by all", "(all columns)"),
    ("select *, count(*) n from events group by all", "(event_id, n, ts, type, user_id)"),
    (
        "select c.* from (select user_id, type from events union all select user_id, type from events) c group by all",
        "(type, user_id)",
    ),
    # ROLLUP / CUBE / GROUPING SETS add subtotal rows: no key
    ("select customer_id, status, count(*) n from orders group by rollup (customer_id, status)", "unknown"),
    ("select customer_id, status, count(*) n from orders group by cube (customer_id, status)", "unknown"),
    ("select customer_id, status, count(*) n from orders group by grouping sets ((customer_id), (status))", "unknown"),
    # HAVING filters groups; equality with a constant pins a grouping column
    ("select customer_id, count(*) n from orders group by 1 having count(*) > 1", "(customer_id)"),
    ("select customer_id, status, count(*) n from orders group by 1, 2 having status = 'paid'", "(customer_id)"),
    # grouping by constants only: one group
    ("select 'x' as k, count(*) n from orders group by 1", "(single row)"),
    # an alias that shadows an input column: GROUP BY refers to the column, not the alias
    ("select date_trunc('day', created_at) as created_at, count(*) n from orders group by created_at", "unknown"),
    # aggregates over an unknown-grain input still produce a known grain
    ("select user_id, type, count(*) n from events group by 1, 2", "(type, user_id)"),
    ("select user_id, min(ts) first_ts from some_unknown_table group by user_id", "(user_id)"),
]

DISTINCT = [
    ("select distinct customer_id from orders", "(customer_id)"),
    ("select distinct customer_id, status from orders", "(customer_id, status)"),
    ("select distinct * from events", "(event_id, ts, type, user_id)"),
    ("select distinct * from some_unknown_table", "(all columns)"),
    ("select distinct user_id, cast(ts as date) as day from events", "(day, user_id)"),
    # DISTINCT over a relation that already has a narrower key keeps the narrower key
    ("select distinct order_id, amount from orders", "(order_id)"),
    ("select distinct order_id, line_no, qty from order_items", "(line_no, order_id)"),
    # DISTINCT ON keeps one row per ON expression (PostgreSQL / DuckDB)
    (
        "select distinct on (customer_id) customer_id, order_id from orders order by customer_id, created_at desc",
        "(customer_id) | (order_id)",
    ),
    ("select distinct on (user_id) user_id, ts from events order by user_id, ts desc", "(user_id)"),
    ("select distinct on (user_id) ts, type from events order by user_id, ts desc", "unknown"),
    # DISTINCT inside an aggregate is unrelated to row grain
    ("select count(distinct customer_id) n from orders", "(single row)"),
    ("select status, count(distinct customer_id) n from orders group by 1", "(status)"),
]


@pytest.mark.parametrize("sql,grain", CASES + DISTINCT)
def test_group_distinct(g, sql, grain):
    assert g.grain(sql, "duckdb") == grain


def test_group_key_is_strict_even_for_nullable_columns(g):
    # GROUP BY treats NULLs as one group, so the key holds including the NULL group
    rel = g("select customer_id, count(*) n from orders group by 1").rel
    (k,) = rel.keys
    assert k.strict
    assert k.basis == frozenset(["GROUP BY"])
    assert "customer_id" not in rel.props.notnull


def test_count_is_never_null_but_sum_can_be(g):
    rel = g("select customer_id, count(*) n, sum(amount) s from orders group by 1").rel
    assert "n" in rel.props.notnull
    assert "s" not in rel.props.notnull


def test_group_columns_determine_aggregates(g):
    # after GROUP BY, the grouping columns functionally determine every output
    rel = g("select customer_id, status, count(*) n from orders group by 1, 2").rel
    assert rel.props.closure(["customer_id", "status"]).has("n")
    assert not rel.props.closure(["customer_id"]).has("n")


def test_distinct_basis(g):
    (k,) = g("select distinct customer_id, status from orders").rel.keys
    assert k.basis == frozenset(["DISTINCT"])


def test_star_in_aggregate_reports_issue(g):
    a = g("select *, count(*) from orders group by order_id")
    assert "star-in-aggregate" in [i.code for i in a.issues]


def test_count_if_is_not_null_except_in_duckdb(g):
    # DuckDB's count_if returns NULL for a group in which the condition is NULL on every row
    sql = "select customer_id, count_if(amount > 5) as n, count(amount) as c from orders group by 1"
    assert "n" in g(sql, "snowflake").rel.props.notnull
    assert "n" not in g(sql, "duckdb").rel.props.notnull
    assert "c" in g(sql, "duckdb").rel.props.notnull
