"""Regression tests for unsound results found by the soundness layer.

Each case here once produced a claim that real data refuted.  They were
found by executing the rule examples in DuckDB (``tests/soundness``) and by
the differential fuzzer after it learned to generate these constructs.
"""

import pytest

J = "from orders o join order_items i on i.order_id = o.order_id"

GRAINS = [
    # --- an aggregate OVER a window does not collapse the query to one row
    ("select sum(amount) over () from orders", None, "unknown"),
    ("select count(*) over (partition by customer_id) from orders", None, "unknown"),
    (f"select sum(o.amount) over (partition by o.customer_id) {J}", None, "unknown"),
    ("select order_id, sum(amount) over (partition by customer_id) from orders", None, "(order_id)"),
    ("select first_value(amount) ignore nulls over (partition by customer_id order by created_at) from orders", None, "unknown"),
    ("select sum(amount) filter (where status = 'paid') over () from orders", "duckdb", "unknown"),
    # ... but a real aggregate inside the window's arguments or ordering does
    ("select sum(sum(amount)) over () from orders", None, "(single row)"),
    ("select rank() over (order by sum(amount)) from orders", None, "(single row)"),
    ("select customer_id, sum(sum(amount)) over () from orders group by 1", None, "(customer_id)"),
    # --- a set-returning function in the SELECT list repeats the row
    ("select order_id, unnest([1, 2]) as x from orders", "duckdb", "unknown"),
    ("select order_id, unnest(array[1, 2]) as x from orders", "postgres", "unknown"),
    ("select order_id, generate_series(1, 3) as x from orders", "postgres", "unknown"),
    ("select order_id, explode(array(1, 2)) as x from orders", "spark", "unknown"),
    ("select order_id, jsonb_array_elements(status::jsonb) as x from orders", "postgres", "unknown"),
    ("select distinct x from (select unnest([1, 2, 2]) as x) t", "duckdb", "(x)"),
    ("select distinct order_id, unnest([1, 2]) as x from orders", "duckdb", "(order_id, x)"),
    # DuckDB's generate_series returns one list per row, not several rows
    ("select order_id, generate_series(1, 3) as x from orders", "duckdb", "(order_id)"),
    # --- subtotal rows: nothing about the grouping columns survives
    ("select distinct n from (select customer_id, count(*) n from orders group by rollup (customer_id)) t", "duckdb", "(n)"),
    ("select distinct n from (select customer_id, count(*) n from orders group by cube (customer_id, status)) t", "duckdb", "(n)"),
    ("select distinct n from (select status, count(*) n from orders group by grouping sets ((status), ())) t", "duckdb", "(n)"),
    # --- joins that sqlglot keeps on the FROM item
    ("from orders o join payments p on p.order_id = o.order_id select o.order_id, p.payment_id", "duckdb", "(payment_id)"),
    ("from orders o join customers c on c.customer_id = o.customer_id", "duckdb", "(order_id)"),
    ("select o.order_id, p.payment_id from (orders o join payments p on p.order_id = o.order_id)", None, "(payment_id)"),
    ("select o.order_id from (orders o join payments p on p.order_id = o.order_id)", None, "unknown"),
    ("select o.order_id from ((orders o join customers c on c.customer_id = o.customer_id))", None, "(order_id)"),
    (("select o.order_id, p.payment_id from (orders o join payments p on p.order_id = o.order_id) "
     "join customers c on c.customer_id = o.customer_id"), None, "(payment_id)"),
    # the right side is itself a join: visible, but nothing is claimed
    (("select o.order_id, p.payment_id from orders o join (payments p join order_items i on i.order_id = p.order_id) "
     "on o.order_id = p.order_id"), None, "unknown"),
    (("select o.order_id from orders o left join (payments p join customers c on c.customer_id = p.amount) "
     "on o.order_id = p.order_id"), None, "unknown"),
]  # fmt: skip


@pytest.mark.parametrize("sql,dialect,grain", GRAINS)
def test_grain(g, sql, dialect, grain):
    assert g.grain(sql, dialect) == grain


def test_window_aggregate_is_not_a_constant(g):
    a = g("select customer_id, sum(amount) over (partition by customer_id) as s from orders")
    assert not a.rel.props.closure(()).has("s")


def test_subtotals_drop_not_null_dependencies_and_constants(g):
    a = g(
        "select order_id, customer_id, status, case when amount > 1 then 1 else 0 end as big, count(*) as n, "
        "grouping(order_id) as lvl from orders where status = 'paid' "
        "group by rollup (order_id, customer_id, status, case when amount > 1 then 1 else 0 end)",
        "duckdb",
    )
    p = a.rel.props
    assert p.keys == ()
    assert p.notnull == {"n"}  # order_id is a primary key, yet NULL in subtotal rows
    assert p.consts == {}  # status = 'paid' no longer holds in every row
    assert not p.closure(["order_id"]).has("customer_id")
    assert not p.closure(["order_id"]).has("lvl")
    assert not p.closure(()).has("n")


def test_from_item_joins_are_classified(g):
    assert g.cards("from orders o join payments p on p.order_id = o.order_id select o.order_id", "duckdb") == [
        "one_to_many"
    ]
    assert g.cards("select 1 from (orders o join customers c on c.customer_id = o.customer_id) "
                   "join payments p on p.order_id = o.order_id") == ["many_to_one", "one_to_many"]  # fmt: skip


def test_nested_join_is_reported_as_unknown_with_all_its_tables(g):
    a = g(
        "select * from orders o join (payments p join order_items i on i.order_id = p.order_id) on o.order_id = p.order_id"
    )
    (j,) = a.joins
    assert j.cardinality == "unknown"
    assert j.severity == "warning"
    assert j.right == "p, i"
    assert j.right_tables == ["order_items", "payments"]
    assert "parenthesised join" in j.message
    assert [i.code for i in a.issues] == ["nested-join"]
    assert set(a.rel.columns) >= {"order_id", "payment_id", "line_no"}
    assert sorted(a.tables) == ["order_items", "orders", "payments"]


# --- a name that could be a real column is not assumed to be the SELECT alias -------------------
# Found by a metamorphic check on GitLab's models: analysing with *less* catalog knowledge
# proved a key that the full catalog (rightly) did not.
DEDUPE = "qualify row_number() over (partition by user_id, ts order by e.event_id) = 1"


def test_qualified_reference_proves_the_column_exists(g):
    # the partition is by the raw e.ts, but the output exposes ts::date: not a key of the output
    known = f"select e.user_id, e.ts::date as ts from events e {DEDUPE}"
    blind = f"select e.user_id, e.ts::date as ts from mystery e {DEDUPE}"
    assert g.grain(known, "snowflake") == "unknown"
    assert g.grain(blind, "snowflake") == "unknown"
    # when the output keeps the partition column itself, the key is there either way
    assert g.grain(f"select e.user_id, e.ts from events e {DEDUPE}", "snowflake") == "(ts, user_id)"
    assert g.grain(f"select e.user_id, e.ts from mystery e {DEDUPE}", "snowflake") == "(ts, user_id)"


@pytest.mark.parametrize(
    "tables, grain, issue",
    [
        # every column is known: `total` can only be the alias
        ("orders m join payments n on m.order_id = n.order_id", "(rn, total)", None),
        # one relation with unknown columns: `total` may be its column, which would win
        ("orders m join mystery n on m.order_id = n.order_id", "unknown", None),
        # two of them: it cannot even be said whose column it would be
        ("mystery_a m join mystery_b n on m.order_id = n.order_id", "unknown", "unresolved-column"),
    ],
)
def test_lateral_alias_is_used_only_when_it_cannot_be_a_column(g, tables, grain, issue):
    sql = f"select m.amount + n.amount as total, row_number() over (partition by total order by m.order_id) as rn from {tables}"
    a = g(sql, "snowflake")
    assert a.grain == grain
    assert [i.code for i in a.issues if i.code == "unresolved-column"] == ([issue] if issue else [])


def test_knowing_more_never_proves_less(g):
    """The same queries with and without the catalog: every key found blind is a key with it."""
    from grainlint import Analyzer, Catalog

    blind = Analyzer(Catalog(), "duckdb")
    for sql in [
        "select order_id, customer_id from orders",
        "select customer_id, count(*) n from orders group by 1",
        "select distinct status, customer_id from orders",
        "select o.order_id, p.payment_id from orders o join payments p on p.order_id = o.order_id",
        "select * from (select *, row_number() over (partition by user_id order by ts) rn from events) t where rn = 1",
        "select o.customer_id, o.status, max(c.name) from orders o left join customers c using (customer_id) group by 1, 2",
        "select order_id from orders union select order_id from payments",
    ]:
        full = g(sql, "duckdb")
        for k in blind.analyze(sql).rel.keys:
            if "*" not in k.cols:
                status = full.rel.key_status(k.cols)
                assert status is not None, sql
                assert status[0] == "strict" or not k.strict, sql
