"""Rules SCAN, PROJECT, RENAME: keys survive projection iff their columns do."""

import pytest

CASES = [
    # (sql, expected grain)
    ("select * from orders", "(order_id)"),
    ("select order_id, amount from orders", "(order_id)"),
    ("select order_id as id, amount from orders", "(id)"),
    ("select o.order_id from orders o", "(order_id)"),
    ("select o.* from orders as o", "(order_id)"),
    ("select amount, status from orders", "unknown"),
    ("select customer_id from orders", "unknown"),
    # composite key needs all of its columns
    ("select order_id, line_no, qty from order_items", "(line_no, order_id)"),
    ("select order_id, qty from order_items", "unknown"),
    ("select line_no, qty from order_items", "unknown"),
    # several candidate keys are all tracked
    ("select * from customers", "(customer_id) | (email)?"),
    ("select email, name from customers", "(email)?"),
    ("select customer_id, email from customers", "(customer_id) | (email)?"),
    # NOT NULL makes a unique column a strict key
    ("select sku from products", "(sku)"),
    ("select * from products", "(product_id) | (sku)"),
    # the same key column under two names: either name is a key
    ("select order_id as a, order_id as b from orders", "(a) | (b)"),
    # no keys known
    ("select * from events", "unknown"),
    ("select event_id from events", "unknown"),
    # unknown table
    ("select * from mystery", "unknown"),
    ("select id from mystery", "unknown"),
    # star modifiers
    ("select * exclude (amount) from orders", "(order_id)"),
    ("select * exclude (order_id) from orders", "unknown"),
    ("select * rename (order_id as id) from orders", "(id)"),
    # derived tables and CTEs are transparent
    ("select * from (select * from orders) x", "(order_id)"),
    ("select x.order_id from (select order_id, amount from orders) as x", "(order_id)"),
    ("with o as (select * from orders) select order_id from o", "(order_id)"),
    ("with o as (select order_id as id from orders), p as (select id as oid from o) select oid from p", "(oid)"),
    ("with o(a, b) as (select order_id, amount from orders) select a from o", "(a)"),
    # ORDER BY / LIMIT n do not change the grain
    ("select * from orders order by amount desc limit 10", "(order_id)"),
    ("select * from orders limit 1", "(single row)"),
    ("select amount from orders order by created_at limit 1", "(single row)"),
]


@pytest.mark.parametrize("sql,expected", CASES)
def test_projection(g, sql, expected):
    assert g.grain(sql, "snowflake") == expected


def test_columns_reported(g):
    a = g("select order_id as id, amount * 2 as double_amount from orders")
    assert a.rel.columns == ("id", "double_amount")
    assert not a.rel.open


def test_star_over_unknown_table_is_open(g):
    a = g("select * from mystery")
    assert a.rel.open
    assert a.unknown_tables == ["mystery"]


def test_unknown_column_in_known_table_reports_issue(g):
    a = g("select o.nope from orders o")
    assert any(i.code == "unknown-column" for i in a.issues)


def test_single_row_strict_nullable_key(g):
    # `regions.region` is a strict key that may hold one NULL
    assert g.grain("select region from regions") == "(region)"


def test_qualified_table_name_matches_catalog(g):
    assert g.grain('select order_id from analytics.shop."ORDERS"') == "(order_id)"


def test_case_insensitive_identifiers(g):
    assert g.grain("SELECT ORDER_ID AS Id FROM Orders") == "(id)"
