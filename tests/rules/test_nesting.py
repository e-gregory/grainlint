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
    # ...where "distinct" means provably different values, not different spellings
    ("select * from (values (1, 'a'), (1.0, 'b')) as t(id, name)", "(name)"),
    ("select * from (values (cast('1' as int), 'a'), (cast('01' as int), 'b')) as t(id, name)", "(name)"),
    ("select * from (values (date '2024-01-01', 'a'), (date '2024-1-1', 'b')) as t(d, name)", "(name)"),
    ("select * from (values (date '2024-01-01', 1), (date '2024-01-02', 1)) as t(d, n)", "(d)"),
    ("select * from (values (cast('7' as bigint), 1), (cast('8' as bigint), 1)) as t(id, n)", "(id)"),
    ("select * from (values ('a', 1), ('a ', 1)) as t(name, n)", "unknown"),
    ("select * from (values ('1', 1), (1, 1)) as t(id, n)", "unknown"),
    # no single column tells the rows apart: a pair of columns, or all of them
    ("select * from (values (1, 'a', 9), (1, 'b', 9), (2, 'a', 9)) as t(id, name, n)", "(id, name)"),
    ("select * from (values (1, 'a', 9), (1, 'b', 9), (2, 'a', 9), (1, 'a', 9)) as t(id, name, n)", "unknown"),
    (
        "select * from (values (1, 'a', 'x'), (1, 'a', 'y'), (1, 'b', 'x'), (2, 'a', 'x')) as t(id, name, tag)",
        "(id, name, tag)",
    ),
    # NULL is a value like any other for a (strict) key over literal rows
    ("select * from (values (1, null), (1, 2), (2, null)) as t(a, b)", "(a, b)"),
    ("select * from (values (1, null), (1, null)) as t(a, b)", "unknown"),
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


@pytest.mark.parametrize(
    "sql,grain",
    [
        # Trino / BigQuery hex literals are constants; their digits are case-insensitive
        ("select * from (values (0xAB, 'a'), (0xCD, 'b')) as t(addr, name)", "(addr) | (name)"),
        ("select * from (values (0xAB, 'a'), (0xab, 'b')) as t(addr, name)", "(name)"),
        ("select * from (values (0xAB, 1), (0xAB, 2), (0xCD, 1)) as t(addr, n)", "(addr, n)"),
        ("select * from (values (X'00AB'), (X'AB')) as t(addr)", "unknown"),
        # typed literals
        ("select * from (values (UINT256 '1'), (UINT256 '2')) as t(n)", "(n)"),
        ("select * from (values (UINT256 '1'), (UINT256 '01')) as t(n)", "unknown"),
        ("select * from (values (TIMESTAMP '2024-01-01'), (TIMESTAMP '2024-01-01 00:00:00')) as t(ts)", "unknown"),
        ("select * from (values (TIMESTAMP '2024-01-01'), (TIMESTAMP '2024-01-02 00:00:00')) as t(ts)", "(ts)"),
        # TRY_CAST may return NULL: neither NOT NULL nor comparable
        ("select * from (values (TRY_CAST('1' AS INTEGER)), (TRY_CAST('x' AS INTEGER))) as t(n)", "unknown"),
    ],
)
def test_values_literal_forms(g, sql, grain):
    assert g.grain(sql, "trino") == grain


def test_hex_literal_is_a_constant(g):
    a = g("select order_id from orders where status = 0xAB", "trino")
    assert a.grain == "(order_id)"
    rel = g("select order_id, status from orders where status = 0xAB", "trino").rel
    assert rel.props.consts == {"status": "x'ab'"}
    rel = g("select * from (values (TRY_CAST('1' AS INTEGER), 1)) as t(n, m)", "trino").rel
    assert rel.props.notnull == {"m"}
