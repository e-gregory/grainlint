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
    (
        f"with r as (select e.*, {RN} as rn from events e), f as (select * from r where rn = 1) select user_id, type from f",
        "(user_id)",
    ),
    (
        f"with r as (select user_id as uid, ts, {RN} as rank_no from events) select uid, ts from r where rank_no = 1",
        "(uid)",
    ),
    # QUALIFY: Snowflake, BigQuery, DuckDB and Databricks
    (f"select * from events qualify {RN} = 1", "(user_id)"),
    (f"select user_id, ts, {RN} as rn from events qualify rn = 1", "(user_id)"),
    (
        "select * from orders qualify row_number() over (partition by customer_id order by created_at desc) = 1",
        "(customer_id) | (order_id)",
    ),
    # partition by an expression: the projected expression is the key
    (
        (
            "select user_id, date_trunc('day', ts) as day, type from events "
            "qualify row_number() over (partition by user_id, date_trunc('day', ts) order by ts) = 1"
        ),
        "(day, user_id)",
    ),
    ("select type from events qualify row_number() over (partition by user_id order by ts) = 1", "unknown"),
    # RANK / DENSE_RANK admit ties, unless the ordering is itself unique within the partition
    ("select * from events qualify rank() over (partition by user_id order by ts desc) = 1", "unknown"),
    ("select * from events qualify dense_rank() over (partition by user_id order by ts desc) = 1", "unknown"),
    (
        "select customer_id, amount from orders qualify rank() over (partition by customer_id order by order_id) = 1",
        "(customer_id)",
    ),
    # COUNT(*) OVER (PARTITION BY k) = 1 keeps only the unduplicated partitions
    ("select * from events qualify count(*) over (partition by user_id) = 1", "(user_id)"),
    (
        "select user_id, type from (select *, count(*) over (partition by user_id, type) as c from events) t where c = 1",
        "(type, user_id)",
    ),
    # a boolean flag "this is row 1 of its partition", filtered later (every Fivetran staging model has one)
    (f"select user_id, ts from (select *, {RN} = 1 as is_latest from events) t where is_latest", "(user_id)"),
    (f"select user_id, ts from (select *, {RN} = 1 as is_latest from events) t where is_latest = true", "(user_id)"),
    (f"select user_id, ts from (select *, {RN} = 1 as is_latest from events) t where t.is_latest is true", "(user_id)"),
    (
        (
            f"with f as (select user_id as uid, type, {RN} <= 1 as is_latest from events), g as (select * from f) "
            "select uid, type from g where is_latest"
        ),
        "(uid)",
    ),
    (
        (
            f"with r as (select *, {RN} as rn from events), f as (select *, rn = 1 as is_latest from r) "
            "select user_id, type from f where is_latest"
        ),
        "(user_id)",
    ),
    (
        (
            f"select user_id, ts from (select *, case when {RN} = 1 then true else false end as is_latest from events) t "
            "where is_latest"
        ),
        "(user_id)",
    ),
    # the other rows, any other test of the flag, a flag over a rank with ties, a hidden partition column: no key
    (f"select user_id, ts from (select *, {RN} = 1 as is_latest from events) t where not is_latest", "unknown"),
    (f"select user_id, ts from (select *, {RN} = 1 as is_latest from events) t where is_latest = false", "unknown"),
    (
        f"select user_id, ts from (select *, {RN} = 1 as is_latest from events) t where is_latest or type = 'x'",
        "unknown",
    ),
    (f"select user_id, ts from (select *, {RN} = 2 as is_second from events) t where is_second", "unknown"),
    (
        f"select user_id, ts from (select *, case when {RN} = 1 then false else true end as f from events) t where f",
        "unknown",
    ),
    (
        "select user_id, ts from (select *, rank() over (partition by user_id order by ts desc) = 1 as f from events) t where f",
        "unknown",
    ),
    (f"select ts from (select ts, {RN} = 1 as is_latest from events) t where is_latest", "unknown"),
    # SELECT * over a table with unknown columns: the partition columns the query names are among them
    (
        "select * from (select *, row_number() over (partition by k1, k2 order by ts desc) as rn from mystery) t where rn = 1",
        "(k1, k2)",
    ),
    (
        "select k1, k2, v from (select *, row_number() over (partition by k1, k2 order by ts desc) as rn from mystery) t where rn = 1",
        "(k1, k2)",
    ),
    (
        (
            "with d as (select m.*, row_number() over (partition by m.k1 order by m.ts) = 1 as is_first from mystery m) "
            "select k1, v from d where is_first"
        ),
        "(k1)",
    ),
    (
        "select k2, v from (select *, row_number() over (partition by k1, k2 order by ts desc) as rn from mystery) t where rn = 1",
        "unknown",
    ),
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
    assert k.strict
    assert "ROW_NUMBER" in k.basis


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


# WHERE r.rn = 1 in the query that joins r: read as if it were written inside r (only as a
# top-level conjunct, and not when a RIGHT/FULL join could NULL-extend r afterwards)
OUTER_RN = [
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id where l.rn = 1"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id where l.rn <= 1"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id "
            "where o.amount > 0 and l.rn = 1"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id where rn = 1"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    # LEFT JOIN: the filter rejects the unmatched rows, so the join is an inner join
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o left join latest l on l.user_id = o.customer_id where l.rn = 1"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    # both sides deduplicated: one-to-one
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select c.customer_id, l.type from customers c left join latest l on l.user_id = c.customer_id "
            "where l.rn = 1"
        ),
        "(customer_id)",
        ["one_to_one"],
    ),
    # not a top-level conjunct: nothing is narrowed
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id "
            "where l.rn = 1 or o.amount > 0"
        ),
        "unknown",
        ["many_to_many"],
    ),
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o left join latest l on l.user_id = o.customer_id "
            "where (l.rn = 1 or l.rn is null)"
        ),
        "unknown",
        ["many_to_many"],
    ),
    # a filter on another column of r is still applied where it is written
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id where l.type = 'x'"
        ),
        "unknown",
        ["many_to_many"],
    ),
    # a later FULL join can NULL-extend r: the filter does not commute with it
    (
        (
            "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
            "from events) select o.order_id, l.type from orders o join latest l on l.user_id = o.customer_id "
            "full join payments p on p.order_id = o.order_id where l.rn = 1"
        ),
        "unknown",
        ["many_to_many", "many_to_many"],
    ),
]


@pytest.mark.parametrize("sql,grain,cards", OUTER_RN)
def test_outer_where_rn_narrows_the_joined_side(g, sql, grain, cards):
    assert (g.grain(sql, "snowflake"), g.cards(sql, "snowflake")) == (grain, cards)


def test_outer_where_rn_message_and_proof(g):
    sql = OUTER_RN[4][0]
    a = g(sql, "snowflake")
    (j,) = a.joins
    assert j.kind == "left"
    assert j.right_unique is True
    assert not j.fans_out
    assert "WHERE l.rn = 1" in j.message
    assert "inner join" in j.message
    (k,) = a.rel.keys
    assert "ROW_NUMBER" in k.basis


def test_outer_where_rn_stops_the_double_counting_warning(g):
    sql = (
        "with latest as (select user_id, type, row_number() over (partition by user_id order by ts desc) as rn "
        "from events) select o.customer_id, sum(o.amount) as total from orders o join latest l "
        "on l.user_id = o.customer_id where l.rn = 1 group by 1"
    )
    a = g(sql, "snowflake")
    assert not [i for i in a.issues if i.code == "fanout-aggregate"]


def test_stellar_trade_agg_window_join(g):
    """int_trade_agg_day: an aggregate joined to a window CTE, deduplicated in the outer WHERE."""
    sql = """
    with agg as (
        select user_id, type, count(*) as n from events group by user_id, type
    ), win as (
        select user_id, type, first_value(ts) over (partition by user_id, type order by ts) as first_ts,
               row_number() over (partition by user_id, type order by ts desc) as dedup_rows
        from events
    )
    select agg.user_id, agg.type, agg.n, win.first_ts
    from agg
    left join win on agg.user_id = win.user_id and agg.type = win.type
    where win.dedup_rows = 1
    """
    a = g(sql, "bigquery")
    assert (a.grain, g.cards(sql, "bigquery")) == ("(type, user_id)", ["one_to_one"])


# plain strings, not f-strings: tests/soundness harvests whole string constants and runs them
PEERS = [
    # T-RANK-PEERS: rows with the same rank are peers and agree on the ORDER BY values, so "rank = 1"
    # fixes them: the latest load of a table that is unique per (day, currency) is unique per currency
    ("select * from daily_rates qualify dense_rank() over (order by day desc) = 1", "(currency)"),
    ("select * from daily_rates qualify rank() over (order by day desc) = 1", "(currency)"),
    ("select currency, rate from daily_rates qualify dense_rank() over (order by day desc) = 1", "(currency)"),
    ("select currency, rate from daily_rates qualify dense_rank() over (order by day desc) <= 1", "(currency)"),
    (
        "select currency, rate from (select *, dense_rank() over (order by day desc) as r from daily_rates) t where r = 1",
        "(currency)",
    ),
    (
        "with t as (select *, dense_rank() over (order by day desc) as r from daily_rates) select currency, rate from t where r = 1",
        "(currency)",
    ),
    # any one rank value is one peer group
    (
        "select currency, rate from (select *, dense_rank() over (order by day desc) as r from daily_rates) t where r = 3",
        "(currency)",
    ),
    # unfiltered, the rank stands in for the ORDER BY columns
    ("select currency, rate, dense_rank() over (order by day desc) as r from daily_rates", "(currency, r)"),
    (
        "select currency, rate from (select *, dense_rank() over (order by day desc) as r from daily_rates) t where r <= 3",
        "unknown",
    ),
    (
        "select currency, rate from (select *, dense_rank() over (order by day desc) as r from daily_rates) t where r = 1 or rate > 1",
        "unknown",
    ),
    # per partition: the latest version of each user
    (
        "select * from users_scd qualify rank() over (partition by user_id order by valid_from desc) = 1",
        "(user_id)",
    ),
    (
        "select user_id, plan from users_scd qualify dense_rank() over (partition by user_id order by valid_from desc) = 1",
        "(user_id)",
    ),
    # ...a rank over other columns says nothing about the key, and a table without a key stays without
    (
        "select user_id, plan from users_scd qualify rank() over (partition by user_id order by valid_to desc) = 1",
        "unknown",
    ),
    (
        "select * from users_scd qualify rank() over (partition by plan order by valid_from desc) = 1",
        "(plan, user_id) | (user_id, valid_from)",
    ),
    ("select * from events qualify rank() over (partition by user_id order by ts desc) = 1", "unknown"),
    # ROW_NUMBER is not a rank of peers: it only keeps one row
    ("select currency, rate from daily_rates qualify row_number() over (order by day desc) = 1", "(single row)"),
    # T-WINDOW-AGG: an aggregate over a whole partition is the same on every row of it
    ("select distinct customer_id, sum(amount) over (partition by customer_id) as total from orders", "(customer_id)"),
    (
        (
            "select distinct customer_id, count(*) over (partition by customer_id) as n, "
            "max(created_at) over (partition by customer_id) as last_at from orders"
        ),
        "(customer_id)",
    ),
    ("select distinct status, min(amount) over () as lowest from orders", "(status)"),
    # the "latest per group" filter written with MAX
    ("select * from users_scd qualify valid_from = max(valid_from) over (partition by user_id)", "(user_id)"),
    (
        (
            "select user_id, plan from (select *, max(valid_from) over (partition by user_id) as m from users_scd) t "
            "where valid_from = m"
        ),
        "(user_id)",
    ),
    ("select * from daily_rates qualify day = max(day) over ()", "(currency)"),
    # ...not a running aggregate (ORDER BY or a frame), and not a value function
    (
        "select distinct customer_id, sum(amount) over (partition by customer_id order by created_at) as total from orders",
        "(customer_id, total)",
    ),
    (
        (
            "select distinct customer_id, sum(amount) over (partition by customer_id rows between 1 preceding "
            "and current row) as total from orders"
        ),
        "(customer_id, total)",
    ),
    (
        "select * from users_scd qualify valid_from = max(valid_from) over (partition by user_id order by valid_to)",
        "(user_id, valid_from)",
    ),
    (
        "select distinct customer_id, lag(amount) over (partition by customer_id order by created_at) as prev from orders",
        "(customer_id, prev)",
    ),
    # ...and the partition has to be the key's: the latest row per plan is not one row per user
    (
        "select * from users_scd qualify valid_from = max(valid_from) over (partition by plan)",
        "(plan, user_id) | (user_id, valid_from)",
    ),
]


@pytest.mark.parametrize("sql,grain", PEERS)
def test_rank_peers_and_whole_partition_aggregates(g, sql, grain):
    assert g.grain(sql, "duckdb") == grain


def test_rank_peers_basis(g):
    rel = g("select currency, rate from daily_rates qualify dense_rank() over (order by day desc) = 1", "duckdb").rel
    (k,) = rel.keys
    assert k.strict
    assert "RANK peers" in k.basis
    rel = g("select * from users_scd qualify valid_from = max(valid_from) over (partition by user_id)", "duckdb").rel
    assert "window aggregate" in rel.keys[0].basis


def test_latest_load_then_join_is_many_to_one(g):
    sql = (
        "with latest as (select * from daily_rates qualify dense_rank() over (order by day desc) = 1) "
        "select o.order_id, l.rate from orders o left join latest l on l.currency = o.status"
    )
    assert g.cards(sql, "duckdb") == ["many_to_one"]
    assert g.grain(sql, "duckdb") == "(order_id)"
