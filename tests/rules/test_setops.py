"""Rules UNION / EXCEPT / INTERSECT."""

import pytest

CASES = [
    # UNION ALL keeps duplicates across branches: no key
    ("select order_id from orders union all select order_id from orders", "unknown"),
    ("select order_id as id from orders union all select payment_id from payments", "unknown"),
    # ...unless a literal discriminator column separates the branches
    (
        "select order_id as id, 'order' as src from orders union all select payment_id, 'payment' from payments",
        "(id, src)",
    ),
    (
        (
            "select 'o' as src, order_id as id from orders union all select 'p', payment_id from payments "
            "union all select 'c', customer_id from customers"
        ),
        "(id, src)",
    ),
    ("select order_id as id, 1 as kind from orders union all select payment_id, 2 from payments", "(id, kind)"),
    # the constants must be different values, not different spellings of one value
    ("select order_id as id, 1 as kind from orders union all select payment_id, 1.0 from payments", "unknown"),
    ("select order_id as id, 'x' as src from orders union all select payment_id, 'x ' from payments", "unknown"),
    (
        (
            "select order_id as id, cast('1' as int) as kind from orders "
            "union all select payment_id, cast('01' as int) from payments"
        ),
        "unknown",
    ),
    (
        (
            "select order_id as id, cast('1' as int) as kind from orders "
            "union all select payment_id, cast('2' as int) from payments"
        ),
        "(id, kind)",
    ),
    (
        (
            "select order_id as id, date '2024-01-01' as d from orders "
            "union all select payment_id, date '2024-01-02' from payments"
        ),
        "(d, id)",
    ),
    ("select order_id as id, 1 as kind from orders union all select payment_id, '1' from payments", "unknown"),
    # no single column separates the branches, but a pair (or more) of constant columns does
    (
        (
            "select order_id as id, 'shop' as project, '1' as version from orders "
            "union all select payment_id, 'shop', '2' from payments "
            "union all select customer_id, 'crm', '1' from customers"
        ),
        "(id, project, version)",
    ),
    (
        (
            "select order_id as id, 'a' as x, 'a' as y, 'a' as z from orders "
            "union all select payment_id, 'a' as x, 'b' as y, 'a' as z from payments "
            "union all select customer_id, 'b' as x, 'a' as y, 'a' as z from customers "
            "union all select product_id, 'b' as x, 'b' as y, 'a' as z from products"
        ),
        "(id, x, y)",
    ),
    (
        (
            "select order_id as id, 'a' as x, 'a' as y, 'a' as z from orders "
            "union all select payment_id, 'a' as x, 'a' as y, 'b' as z from payments "
            "union all select customer_id, 'a' as x, 'b' as y, 'a' as z from customers "
            "union all select product_id, 'b' as x, 'a' as y, 'a' as z from products"
        ),
        "(id, x, y, z)",
    ),
    # ...not when two branches agree on every constant
    (
        (
            "select order_id as id, 'shop' as project, '1' as version from orders "
            "union all select payment_id, 'shop', '2' from payments "
            "union all select customer_id, 'shop', '1' from customers"
        ),
        "unknown",
    ),
    # ...and a column that is not constant in some branch does not count
    (
        (
            "select order_id as id, 'shop' as project, status as version from orders "
            "union all select payment_id, 'shop', '2' from payments "
            "union all select customer_id, 'crm', '1' from customers"
        ),
        "unknown",
    ),
    # same literal in two branches does not separate them
    ("select order_id as id, 'x' as src from orders union all select payment_id, 'x' from payments", "unknown"),
    # a branch without a key spoils the result
    ("select order_id as id, 'o' as src from orders union all select order_id, 'p' from payments", "unknown"),
    # the discriminator must be projected
    (
        "select id from (select order_id as id, 'o' as src from orders union all select payment_id, 'p' from payments) t",
        "unknown",
    ),
    # UNION (distinct): the whole row is a key
    ("select order_id from orders union select order_id from payments", "(order_id)"),
    ("select customer_id, status from orders union select customer_id, region from customers", "(customer_id, status)"),
    ("select order_id as id, 'o' as src from orders union select payment_id, 'p' from payments", "(id, src)"),
    # INTERSECT / EXCEPT are distinct and return a subset of the left branch: its keys survive
    ("select customer_id from orders intersect select customer_id from customers", "(customer_id)"),
    ("select order_id, status from orders except select order_id, method from payments", "(order_id)"),
    (
        "select customer_id, status from orders except select customer_id, region from customers",
        "(customer_id, status)",
    ),
    # the ALL variants only inherit the left branch's keys
    ("select order_id, status from orders except all select order_id, method from payments", "(order_id)"),
    ("select customer_id, status from orders except all select customer_id, region from customers", "unknown"),
    # column names come from the first branch
    ("select order_id as a from orders union select payment_id as b from payments", "(a)"),
    # set operations nested in CTEs and regrouped
    (
        (
            "with u as (select customer_id from orders union all select customer_id from customers) "
            "select customer_id, count(*) n from u group by 1"
        ),
        "(customer_id)",
    ),
    (
        (
            "with u as (select order_id as id, 'o' as src from orders union all select payment_id, 'p' from payments) "
            "select src, id from u where src = 'o'"
        ),
        "(id)",
    ),
]


@pytest.mark.parametrize("sql,grain", CASES)
def test_setop(g, sql, grain):
    assert g.grain(sql, "duckdb") == grain


def test_union_all_discriminator_basis(g):
    rel = g("select order_id as id, 'o' as src from orders union all select payment_id, 'p' from payments").rel
    (k,) = rel.keys
    assert k.strict
    assert any("UNION ALL" in b for b in k.basis)


def test_union_notnull_needs_every_branch(g):
    rel = g("select order_id as id, status from orders union all select payment_id, method from payments").rel
    assert "id" in rel.props.notnull
    assert "status" not in rel.props.notnull


def test_union_branch_joins_are_reported(g):
    a = g(
        "select o.order_id from orders o join payments p on p.order_id = o.order_id "
        "union all select o.order_id from orders o join customers c on c.customer_id = o.customer_id"
    )
    assert sorted(j.cardinality for j in a.joins) == ["many_to_one", "one_to_many"]


def test_union_all_hex_discriminator(g):
    sql = "select order_id as id, {} as token from orders union all select payment_id, {} from payments"
    assert g.grain(sql.format("0xAB", "0xCD"), "trino") == "(id, token)"
    assert g.grain(sql.format("0xAB", "0xab"), "trino") == "unknown"


def test_composite_discriminator_keeps_each_branch_key(g):
    rel = g(
        "select order_id, line_no, 'a' as src, 1 as v from order_items "
        "union all select order_id, line_no, 'a', 2 from order_items "
        "union all select order_id, line_no, 'b', 1 from order_items"
    ).rel
    assert rel.describe() == "(line_no, order_id, src, v)"
    assert {"src", "v"} <= rel.props.notnull
    assert rel.props.consts == {}
