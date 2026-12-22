"""Rule FILTER: equalities pin columns and shrink keys; IS NOT NULL upgrades lax keys."""

import pytest

CASES = [
    # pinning part of a composite key leaves the rest
    ("select * from order_items where order_id = 5", "(line_no)"),
    ("select line_no, qty from order_items where order_id = 5", "(line_no)"),
    ("select qty from order_items where order_id = 5", "unknown"),
    ("select * from order_items where order_id = 5 and line_no = 1", "(single row)"),
    ("select * from orders where order_id = 1", "(single row)"),
    ("select status from orders where 1 = order_id", "(single row)"),
    # non-pinning predicates leave the key alone
    ("select * from orders where order_id in (1, 2)", "(order_id)"),
    ("select * from orders where amount > 10 and status <> 'x'", "(order_id)"),
    ("select * from order_items where order_id = 5 or line_no = 1", "(line_no, order_id)"),
    ("select * from order_items where not (order_id = 5)", "(line_no, order_id)"),
    # filtering out NULLs turns a UNIQUE (lax) key into a strict key
    ("select email from customers where email is not null", "(email)"),
    ("select email from customers where email like '%@x.com'", "(email)"),
    ("select email from customers where email > 'a'", "(email)"),
    ("select email from customers where name is not null", "(email)?"),
    # equality with a constant on a unique column: at most one row
    ("select name from customers where email = 'a@x.com'", "(single row)"),
    # column equalities make columns interchangeable
    ("select line_no from order_items where order_id = line_no", "(line_no)"),
    ("select product_id, line_no from order_items where order_id = product_id", "(line_no, product_id)"),
    # an uncorrelated scalar subquery is a constant
    ("select line_no from order_items where order_id = (select max(order_id) from orders)", "(line_no)"),
    # LIMIT 1 / TOP 1
    ("select * from events limit 1", "(single row)"),
    ("select * from events order by ts desc limit 1", "(single row)"),
    ("select * from events limit 10", "unknown"),
    ("select * from orders limit 10", "(order_id)"),
    # filters inside subqueries propagate outwards
    ("select line_no from (select * from order_items where order_id = 5) t", "(line_no)"),
    # IS NULL pins a column too
    ("select day from daily_rates where currency is null", "(day)"),
]


@pytest.mark.parametrize("sql,grain", CASES)
def test_filter(g, sql, grain):
    assert g.grain(sql, "duckdb") == grain


def test_filter_marks_columns_not_null(g):
    rel = g(
        "select customer_id, status, amount from orders where customer_id = 3 and amount > 0 and status is not null"
    ).rel
    assert {"customer_id", "status", "amount"} <= set(rel.props.notnull)


def test_null_safe_equality_does_not_imply_not_null(g):
    rel = g("select customer_id, order_id from orders where customer_id is not distinct from 3", "duckdb").rel
    assert "customer_id" in rel.props.notnull  # equal to a non-NULL constant
    rel = g(
        "select o.customer_id, c.customer_id as cid from orders o join regions r on o.status is not distinct from r.region "
        "join customers c on true",
        "duckdb",
    ).rel
    assert "customer_id" not in rel.props.notnull


def test_constant_columns_are_recorded(g):
    rel = g("select order_id, status from orders where status = 'paid'").rel
    assert rel.props.consts.get("status") == "'paid'"
    assert rel.props.closure([]).has("status")


# sqlglot reads PostgreSQL's IS NOT NULL as Is(x, NULL, negate=True), not NOT (x IS NULL):
# it must not be taken for IS NULL
@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "snowflake"])
def test_is_not_null_is_not_is_null(g, dialect):
    assert g.grain("select day, currency from daily_rates where currency is not null", dialect) == "(currency, day)"
    assert g.grain("select day from daily_rates where currency is null", dialect) == "(day)"
    assert g.grain("select day from daily_rates where not (currency is not null)", dialect) == "(day)"
    rel = g("select email from customers where email is not null", dialect).rel
    assert rel.describe() == "(email)"
    assert "email" in rel.props.notnull


@pytest.mark.parametrize("dialect", ["postgres", "duckdb"])
def test_is_not_null_on_the_right_side_is_not_an_anti_join(g, dialect):
    sql = "select o.order_id, i.line_no from orders o left join order_items i on i.order_id = o.order_id where i.order_id is not null"
    assert g.cards(sql, dialect) == ["one_to_many"]
    sql = "select o.order_id from orders o left join order_items i on i.order_id = o.order_id where i.order_id is null"
    assert g.cards(sql, dialect) == ["anti"]


@pytest.mark.parametrize("dialect", ["postgres", "duckdb"])
def test_is_not_null_pair_is_not_null_safe_equality(g, dialect):
    # a = b OR (a IS NOT NULL AND b IS NOT NULL) does not make a and b interchangeable
    sql = (
        "select o.order_id, c.customer_id from orders o join customers c "
        "on o.customer_id = c.customer_id or (o.customer_id is not null and c.customer_id is not null)"
    )
    assert g.cards(sql, dialect) != ["many_to_one"]
    assert g.grain("select line_no from order_items where order_id is not true", dialect) == "unknown"
