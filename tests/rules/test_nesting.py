"""CTEs, derived tables, correlated subqueries, VALUES."""

import pytest

AGG = "select customer_id, count(*) n from orders group by 1"

CASES = [
    (f"with a as ({AGG}) select * from a", "(customer_id)"),
    (
        f"with a as ({AGG}), b as (select a.*, c.name from a join customers c using (customer_id)) select * from b",
        "(customer_id)",
    ),
    (f"select t.customer_id from ({AGG}) t", "(customer_id)"),
    (f"select n from ({AGG}) t", "unknown"),
    # a CTE shadows a catalog table of the same name
    ("with orders as (select customer_id from customers) select * from orders", "(customer_id)"),
    # CTE / derived-table column lists rename positionally
    ("with t(a, b) as (select order_id, amount from orders) select a from t", "(a)"),
    ("select x from (select order_id from orders) as t(x)", "(x)"),
    # CTEs defined inside a subquery, and a CTE referring to an earlier one
    ("select * from (with z as (select distinct user_id from events) select * from z) q", "(user_id)"),
    (
        "with a as (select distinct user_id from events), b as (select * from a where user_id > 3) select * from b",
        "(user_id)",
    ),
    # the same CTE used twice
    (
        f"with t as ({AGG}) select a.customer_id, b.n from t a join t b on a.customer_id = b.customer_id",
        "(customer_id)",
    ),
    # scalar / EXISTS / IN subqueries filter or decorate rows without changing the grain
    (
        "select o.order_id, (select max(p.amount) from payments p where p.order_id = o.order_id) m from orders o",
        "(order_id)",
    ),
    ("select * from orders o where exists (select 1 from payments p where p.order_id = o.order_id)", "(order_id)"),
    (
        "select * from orders o where o.customer_id in (select customer_id from customers where region = 'EU')",
        "(order_id)",
    ),
    ("select * from orders o where o.amount > (select avg(amount) from orders)", "(order_id)"),
    # VALUES with distinct literals in a column
    ("select * from (values (1, 'a'), (2, 'b')) as t(id, name)", "(id) | (name)"),
    ("select * from (values (1, 'a'), (1, 'b')) as t(id, name)", "(name)"),
    ("select * from (values (1, 'a'), (1, 'a')) as t(id, name)", "unknown"),
    # recursive CTEs are not analysed
    ("with recursive r as (select 1 as n union all select n + 1 from r where n < 5) select * from r", "unknown"),
    # FROM-less select: a single row
    ("select 1 as a, 'x' as b", "(single row)"),
    ("select current_date as d", "(single row)"),
    ("select unnest([1, 2, 2]) as x", "unknown"),
]


@pytest.mark.parametrize("sql,grain", CASES)
def test_nesting(g, sql, grain):
    assert g.grain(sql, "duckdb") == grain


def test_every_cte_gets_its_own_grain(g):
    sql = f"""with per_customer as ({AGG}),
    enriched as (select p.*, c.email from per_customer p join customers c using (customer_id)),
    raw as (select customer_id, amount from orders)
    select * from enriched"""
    a = g(sql)
    got = {s.name: s.rel.describe() for s in a.selects}
    assert got["per_customer"] == "(customer_id)"
    assert got["enriched"] == "(customer_id) | (email)?"
    assert got["raw"] == "unknown"
    assert [s.kind for s in a.selects if s.name in ("per_customer", "enriched", "raw")] == ["cte"] * 3
    assert a.selects[-1].kind == "final"


def test_select_positions(g):
    sql = "with a as (\n  select customer_id, count(*) n\n  from orders group by 1\n)\nselect * from a"
    a = g(sql)
    cte, final = a.selects
    # a CTE is annotated at its name, the final query at its SELECT keyword
    assert (cte.line, cte.col) == (1, 6)
    assert sql[cte.start] == "a"
    assert (final.line, final.col) == (5, 1)


def test_recursive_cte_issue(g):
    a = g("with recursive r as (select 1 as n union all select n + 1 from r where n < 5) select * from r")
    assert [i.code for i in a.issues] == ["recursive-cte"]


def test_correlated_subquery_grain_is_per_outer_row(g):
    # inside the correlated subquery, the outer reference acts as a constant
    a = g("select o.order_id, (select count(*) from payments p where p.order_id = o.order_id) n from orders o")
    sub = [s for s in a.selects if s.kind == "subquery"]
    assert sub
    assert sub[0].rel.describe() == "(single row)"


def test_tables_and_unknown_tables(g):
    a = g(
        "with x as (select * from orders) select * from x join mystery m on m.id = x.order_id join customers using (customer_id)"
    )
    assert a.tables == ["customers", "mystery", "orders"]
    assert a.unknown_tables == ["mystery"]
