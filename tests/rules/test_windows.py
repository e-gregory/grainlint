"""Rule WINDOW: ROW_NUMBER() ... = 1 keeps one row per partition."""

import pytest

RN = "row_number() over (partition by user_id order by ts desc)"

CASES = [
    # the classic deduplication subquery
    (f"select * from (select *, {RN} as rn from events) t where rn = 1", "(user_id)"),
    (f"select user_id, ts from (select *, {RN} as rn from events) t where rn = 1", "(user_id)"),
    (f"select user_id, ts from (select *, {RN} as rn from events) t where t.rn = 1", "(user_id)"),
    (f"select ts from (select *, {RN} as rn from events) t where rn = 1", "unknown"),
    (f"select user_id, ts from (select *, {RN} as rn from events) t where 1 = rn", "(user_id)"),
    (f"select user_id, ts from (select *, {RN} as rn from events) t where rn <= 1", "(user_id)"),
    (f"select user_id, ts from (select *, {RN} as rn from events) t where rn < 2", "(user_id)"),
    # any single rank value keeps one row per partition
    (f"select user_id, ts from (select *, {RN} as rn from events) t where rn = 2", "(user_id)"),
    # unfiltered: (partition, rn) is the key
    (f"select user_id, ts, {RN} as rn from events", "(rn, user_id)"),
    (f"select user_id, ts, rn from (select *, {RN} as rn from events) t where rn <= 3", "(rn, user_id)"),
    (f"select user_id, ts from (select *, {RN} as rn from events) t where rn <= 3", "unknown"),
    # a disjunction does not filter down to one row
    (f"select user_id, rn from (select *, {RN} as rn from events) t where rn = 1 or type = 'x'", "(rn, user_id)"),
    # no PARTITION BY: the row number alone is a key, and rn = 1 is a single row
    ("select row_number() over (order by ts) as rn, type from events", "(rn)"),
    ("select type from (select *, row_number() over (order by ts) as rn from events) t where rn = 1", "(single row)"),
    # through CTEs and renames
    (f"with r as (select e.*, {RN} as rn from events e), f as (select * from r where rn = 1) select user_id, type from f",
     "(user_id)"),
    (f"with r as (select user_id as uid, ts, {RN} as rank_no from events) select uid, ts from r where rank_no = 1", "(uid)"),
    # QUALIFY (Snowflake, BigQuery, DuckDB, Databricks)
    (f"select * from events qualify {RN} = 1", "(user_id)"),
    (f"select user_id, ts, {RN} as rn from events qualify rn = 1", "(user_id)"),
    ("select * from orders qualify row_number() over (partition by customer_id order by created_at desc) = 1",
     "(customer_id) | (order_id)"),
    # partition by an expression: the projected expression is the key
    ("select user_id, date_trunc('day', ts) as day, type from events "
     "qualify row_number() over (partition by user_id, date_trunc('day', ts) order by ts) = 1", "(day, user_id)"),
    ("select type from events qualify row_number() over (partition by user_id order by ts) = 1", "unknown"),
    # RANK / DENSE_RANK admit ties, unless the ordering is itself unique within the partition
    ("select * from events qualify rank() over (partition by user_id order by ts desc) = 1", "unknown"),
    ("select * from events qualify dense_rank() over (partition by user_id order by ts desc) = 1", "unknown"),
    ("select customer_id, amount from orders qualify rank() over (partition by customer_id order by order_id) = 1",
     "(customer_id)"),
    # COUNT(*) OVER (PARTITION BY k) = 1 keeps only the unduplicated partitions
    ("select * from events qualify count(*) over (partition by user_id) = 1", "(user_id)"),
    ("select user_id, type from (select *, count(*) over (partition by user_id, type) as c from events) t where c = 1",
     "(type, user_id)"),
    # window functions never change the grain on their own
    ("select order_id, sum(amount) over (partition by customer_id) s from orders", "(order_id)"),
    ("select order_id, lag(amount) over (partition by customer_id order by created_at) prev from orders", "(order_id)"),
    ("select user_id, first_value(type) over (partition by user_id order by ts) f from events", "unknown"),
]


@pytest.mark.parametrize("sql,grain", CASES)
def test_window(g, sql, grain):
    assert g.grain(sql, "snowflake") == grain


def test_row_number_key_is_strict_with_basis(g):
    rel = g(f"select user_id, type from events qualify {RN} = 1", "snowflake").rel
    (k,) = rel.keys
    assert k.strict and "ROW_NUMBER" in k.basis


def test_rn_filter_in_outer_query_of_join(g):
    sql = f"""
    with latest as (select user_id, type, {RN} as rn from events)
    select o.order_id, l.type
    from orders o
    left join latest l on l.user_id = o.customer_id and l.rn = 1
    """
    a = g(sql, "snowflake")
    assert a.grain == "(order_id)"
    assert [j.cardinality for j in a.joins] == ["many_to_one"]


def test_dedup_then_join_is_many_to_one(g):
    sql = f"""
    with latest as (select * from events qualify {RN} = 1)
    select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id
    """
    a = g(sql, "snowflake")
    assert (a.grain, [j.cardinality for j in a.joins]) == ("(order_id)", ["many_to_one"])
