"""The remarks behind declared-key findings, checked on data.

A remark is not a fact the analysis builds on, but a finding quotes it ("the query returns
one row per (o.order_id), and o.order_id is not selected"), so it has to be true:

* ``hidden``: the rows of the query are at most one per the named identity.  Checked by
  running the query with the missing columns selected as well.
* ``union``: the key holds within each UNION ALL branch.  Checked by running each branch.
"""

from __future__ import annotations

import pytest

from grainlint import Analyzer, Catalog
from grainlint.analyzer import BRANCH
from tests.conftest import SHOP

CAT = Catalog.from_dict(SHOP)

# (query, the same query with the hidden identity selected as _id1, _id2, ...)
HIDDEN = [
    ("select customer_id, amount from orders", "select customer_id, amount, order_id as _id1 from orders"),
    (
        "select order_id, qty from order_items where qty > 1",
        "select order_id, qty, line_no as _id1 from order_items where qty > 1",
    ),
    (
        "select o.customer_id, c.name from orders o join customers c on c.customer_id = o.customer_id",
        "select o.customer_id, c.name, o.order_id as _id1 from orders o join customers c on c.customer_id = o.customer_id",
    ),
    (
        "with a as (select customer_id, amount from orders), b as (select customer_id from a where amount > 1) select * from b",
        (
            "with a as (select customer_id, amount, order_id from orders), b as (select customer_id, order_id from a where amount > 1) "
            "select customer_id, order_id as _id1 from b"
        ),
    ),
    (
        "select sum(amount) a from orders group by customer_id",
        "select sum(amount) a, customer_id as _id1 from orders group by customer_id",
    ),
    (
        "select i.qty from order_items i join orders o on o.order_id = i.order_id where o.status = 'paid'",
        "select i.qty, i.order_id as _id1, i.line_no as _id2 from order_items i join orders o on o.order_id = i.order_id where o.status = 'paid'",
    ),
]


@pytest.mark.parametrize("sql,with_identity", HIDDEN)
def test_the_hidden_identity_identifies_the_rows(sql, with_identity, shop_dbs):
    rel = Analyzer(CAT, "duckdb").analyze(sql).rel
    assert rel.hidden is not None
    assert not rel.keys
    n = len(rel.hidden.missing)
    ids = ", ".join(f"_id{i + 1}" for i in range(n))
    shown = [c for c in rel.hidden.cols if c not in rel.hidden.missing and "." not in c]
    by = ", ".join([ids, *shown])
    for con in shop_dbs:
        dup = con.execute(
            f"select count(*) from (select {by} from ({with_identity}) group by {by} having count(*) > 1)"
        ).fetchone()[0]
        assert dup == 0, f"{sql}\nclaimed one row per {rel.hidden.describe()}"


UNIONS = [
    "select order_id, amount from orders union all select order_id, amount from orders where amount > 5",
    "select order_id, line_no from order_items union all select order_id, 0 from orders union all select order_id, line_no from order_items",
    "select customer_id, email from customers union all select customer_id, name from customers",
    "with u as (select order_id as id, status as s from orders union all select customer_id, region from customers) select id, s from u",
]


@pytest.mark.parametrize("sql", UNIONS)
def test_a_union_remark_holds_in_every_branch(sql, shop_dbs):
    rel = Analyzer(CAT, "duckdb").analyze(sql).rel
    remarks = [c for c in rel.props.conds if c.op == "union"]
    assert remarks
    assert not rel.keys
    assert rel.hidden is not None
    assert rel.hidden.missing == (BRANCH,)
    body = sql[sql.index("(") + 1 : sql.rindex(")")] if sql.startswith("with") else sql
    branches = body.split(" union all ")
    names = list(rel.columns)
    for c in remarks:
        assert c.value is not None
        assert int(c.value) == len(branches)
        for con in shop_dbs:
            for b in branches:
                cols = [d[0] for d in con.execute(b).description]
                key = ", ".join(f'"{cols[names.index(k)]}"' for k in sorted(c.key.cols))
                where = (
                    ""
                    if c.key.strict
                    else " where " + " and ".join(f'"{cols[names.index(k)]}" is not null' for k in c.key.cols)
                )
                dup = con.execute(
                    f"select count(*) from (select {key} from ({b}){where} group by {key} having count(*) > 1)"
                ).fetchone()[0]
                assert dup == 0, f"{b}\nclaimed unique on {sorted(c.key.cols)} within the branch"
