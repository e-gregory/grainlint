"""Remarks for diagnostics: why a relation has no key, and what is still known about its rows.

None of this is a fact that anything is derived from.  ``RelType.hidden`` names the row identity
a SELECT list left out; a ``union`` remark names a key that holds within each UNION ALL branch;
a ``null`` remark names a column written as a literal NULL.  The dbt layer turns them into
findings about a declared ``unique_key`` (``tests/dbt/test_declared_keys.py``).
"""

import pytest

from grainlint.analyzer import BRANCH

HIDDEN = [
    # the key of what is read is not selected
    ("select customer_id, amount from orders", ("orders.order_id",), ("orders.order_id",)),
    (
        "select o.customer_id from orders o join customers c on c.customer_id = o.customer_id",
        ("o.order_id",),
        ("o.order_id",),
    ),
    ("select order_id, qty from order_items", ("order_items.line_no", "order_id"), ("order_items.line_no",)),
    # through CTEs and further SELECTs that add no key
    (
        "with a as (select customer_id, amount from orders), b as (select customer_id from a where amount > 1) select * from b",
        ("orders.order_id",),
        ("orders.order_id",),
    ),
    # a join to a relation of unknown grain leaves no key at all; the rows still belong to rows of the first relation
    (
        "select o.customer_id, m.x from orders o left join mystery m on m.k = o.customer_id",
        ("o.order_id",),
        ("o.order_id",),
    ),
    # GROUP BY columns that are not selected
    ("select sum(amount) a from orders group by customer_id", ("orders.customer_id",), ("orders.customer_id",)),
    # a UNION ALL of keyed branches: one row per key and branch, and the branch is not a column
    ("select order_id from orders union all select order_id from orders", ("order_id", BRANCH), (BRANCH,)),
    (
        "with u as (select order_id, amount from orders union all select order_id, amount from orders) select order_id from u",
        ("order_id", BRANCH),
        (BRANCH,),
    ),
]
NOT_HIDDEN = [
    "select order_id, amount from orders",  # has a key
    "select * from events",  # nothing known about the rows
    "select type from events",
    "select o.customer_id from orders o where o.order_id = 7",  # the missing column is fixed by the filter
    "select o.customer_id, m.x from orders o left join mystery m on m.k = o.customer_id where o.order_id = 7",
    "select distinct customer_id from orders",
    "select order_id, 'a' as src from orders union all select order_id, 'b' from orders",  # branches told apart
    "select order_id from orders union all select customer_id from customers union all select user_id from events",
]


@pytest.mark.parametrize("sql,cols,missing", HIDDEN)
def test_the_row_identity_a_select_leaves_out(g, sql, cols, missing):
    rel = g(sql, "duckdb").rel
    assert not rel.keys
    assert rel.hidden is not None
    assert (rel.hidden.cols, rel.hidden.missing) == (cols, missing)


@pytest.mark.parametrize("sql", NOT_HIDDEN)
def test_no_identity_is_claimed(g, sql):
    assert g(sql, "duckdb").rel.hidden is None


def remarks(rel, op):
    return sorted(
        (c.term, c.value, tuple(sorted(c.key.cols)) if c.key else None) for c in rel.props.conds if c.op == op
    )


def test_a_key_of_every_union_all_branch_is_remembered():
    from grainlint import Analyzer, Catalog
    from tests.conftest import SHOP

    an = Analyzer(Catalog.from_dict(SHOP), "duckdb")
    rel = an.analyze("select order_id, amount from orders union all select order_id, amount from orders").rel
    assert remarks(rel, "union") == [("order_id", "2", ("order_id",))]
    # renamed and projected with the relation
    rel = an.analyze("with u as (select order_id, amount from orders union all select order_id, amount from orders) "
                     "select order_id as id, amount from u where amount > 0").rel  # fmt: skip
    assert remarks(rel, "union") == [("id", "2", ("id",))]
    # not a key of every branch, or UNION (distinct): no remark
    assert not remarks(an.analyze("select order_id from orders union all select user_id from events").rel, "union")
    # with a column that tells the branches apart the union has a key of its own; order_id alone still is none
    rel = an.analyze("select order_id, 'a' s from orders union all select order_id, 'b' from orders").rel
    assert rel.describe() == "(order_id, s)"
    assert remarks(rel, "union") == [("order_id", "2", ("order_id",))]
    assert not remarks(an.analyze("select order_id from orders union select order_id from orders").rel, "union")


def test_a_literal_null_column_is_remembered():
    from grainlint import Analyzer, Catalog
    from tests.conftest import SHOP

    an = Analyzer(Catalog.from_dict(SHOP), "duckdb")
    rel = an.analyze("select order_id, cast(null as int) as line_no, null as other from orders").rel
    assert remarks(rel, "null") == [("line_no", None, None), ("other", None, None)]
    rel = an.analyze("with u as (select order_id, line_no from order_items union all select order_id, null from orders) "
                     "select order_id, line_no as n from u").rel  # fmt: skip
    assert remarks(rel, "null") == [("n", None, None)]
    rel = an.analyze("with u as (select order_id, line_no from order_items union all select order_id, null from orders) "
                     "select order_id, line_no from u where line_no is not null").rel  # fmt: skip
    assert "line_no" in rel.props.notnull  # the dbt layer ignores the remark for a column that is filtered NOT NULL
    assert not remarks(an.analyze("select order_id, line_no from order_items").rel, "null")
