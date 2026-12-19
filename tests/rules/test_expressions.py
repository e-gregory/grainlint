"""Expression rules: which computed columns still identify a row."""

import pytest

from grainlint import Options

CASES = [
    # non-injective functions lose the key
    ("select order_id % 10 as bucket from orders", "unknown"),
    ("select lower(email) as email from customers", "unknown"),
    ("select cast(created_at as date) as d, order_id::date as od from orders", "unknown"),
    ("select order_id > 5 as big from orders", "unknown"),
    # casts to non-lossy types keep distinct values distinct (assumption: cast)
    ("select cast(order_id as varchar) as id from orders", "(id)"),
    ("select order_id::text as id, amount from orders", "(id)"),
    # shifting by a constant is injective
    ("select order_id + 1000 as id from orders", "(id)"),
    ("select 1000 + order_id as id from orders", "(id)"),
    ("select -order_id as id from orders", "(id)"),
    # hashing a key (assumption: hash)
    ("select md5(cast(order_id as varchar)) as sk from orders", "(sk)"),
    ("select sha2(order_id::varchar, 256) as sk from orders", "(sk)"),
    # composite surrogate keys: dbt_utils.generate_surrogate_key expands to this
    (
        "select md5(cast(coalesce(cast(order_id as varchar), '_dbt_utils_surrogate_key_null_') || '-' || "
        "coalesce(cast(line_no as varchar), '_dbt_utils_surrogate_key_null_') as varchar)) as sk, qty from order_items",
        "(sk)",
    ),
    ("select order_id || '-' || line_no as k from order_items", "(k)"),
    # no separator: ('1','23') and ('12','3') collide
    ("select order_id || line_no as k from order_items", "unknown"),
    # only part of the key
    ("select md5(cast(order_id as varchar)) as sk from order_items", "unknown"),
    # a key plus a constant
    ("select 'shop' as src, order_id from orders", "(order_id)"),
    # COALESCE(key, literal): sentinel assumed not to collide
    ("select coalesce(customer_id, -1) as c from customers", "(c)"),
    # NULLIF keeps non-NULL results distinct: a lax key
    ("select nullif(order_id, 0) as id from orders", "(id)?"),
    # concatenation with a nullable column is NULL-propagating: unique where non-NULL (lax)
    ("select order_id || '-' || status as k from orders", "(k)?"),
    ("select customer_id || '-' || email as k from customers", "(k)?"),
    # window functions and non-deterministic functions never carry a key
    ("select sum(amount) over (partition by customer_id) as s from orders", "unknown"),
    ("select uuid_string() as u, amount from orders", "unknown"),
]


@pytest.mark.parametrize("sql,expected", CASES)
def test_expression(g, sql, expected):
    assert g.grain(sql, "snowflake") == expected


STRICT_CASES = [
    ("select cast(order_id as varchar) as id from orders", "unknown"),
    ("select md5(cast(order_id as varchar)) as sk from orders", "unknown"),
    ("select order_id || '-' || line_no as k from order_items", "unknown"),
    ("select coalesce(customer_id, -1) as c from customers", "unknown"),
    # no assumption needed
    ("select order_id + 1 as id from orders", "(id)"),
    ("select order_id as id from orders", "(id)"),
]


@pytest.mark.parametrize("sql,expected", STRICT_CASES)
def test_strict_mode_drops_assumptions(g, sql, expected):
    assert g.grain(sql, "snowflake", options=Options.strict()) == expected


def test_assumptions_are_recorded_in_basis(g):
    a = g("select md5(cast(order_id as varchar)) as sk from orders", "snowflake")
    (key,) = a.rel.keys
    assert {"assume:hash", "assume:cast"} <= set(key.basis)
    assert "declared:orders" in key.basis


def test_plain_projection_has_no_assumptions(g):
    a = g("select order_id from orders")
    (key,) = a.rel.keys
    assert not [b for b in key.basis if b.startswith("assume:")]


def test_derived_column_is_functionally_dependent(g):
    # status_label depends on status, so grouping by both is grouping by status
    sql = """
    with o as (select order_id, status, upper(status) as status_label from orders)
    select status, status_label, count(*) as n from o group by 1, 2
    """
    assert g.grain(sql) == "(status)"


def test_literal_only_select_is_not_keyed(g):
    assert g.grain("select 1 as one from orders") == "unknown"


def test_not_null_tracking(g):
    a = g("select order_id, coalesce(status, 'x') as s, count(*) over () as n, amount from orders")
    assert {"order_id", "s", "n"} <= set(a.rel.props.notnull)
    assert "amount" not in a.rel.props.notnull
