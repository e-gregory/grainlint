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
        (
            "select md5(cast(coalesce(cast(order_id as varchar), '_dbt_utils_surrogate_key_null_') || '-' || "
            "coalesce(cast(line_no as varchar), '_dbt_utils_surrogate_key_null_') as varchar)) as sk, qty from order_items"
        ),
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


# Concatenated keys and NULL.  Most warehouses return NULL from CONCAT / || when any part is
# NULL: the key is then unique only where it is non-NULL (lax).  CONCAT_WS, and CONCAT in
# PostgreSQL, DuckDB, SQL Server (and || in Oracle), skip NULL parts instead, and
# (NULL, 'b') collides with ('', 'b'): not injective unless every part is non-NULL.
CONCAT_NULLS = [
    ("bigquery", "select concat(order_id, '-', status) as k from orders", "(k)?"),
    ("trino", "select concat(order_id, '-', status) as k from orders", "(k)?"),
    ("spark", "select concat(order_id, '-', status) as k from orders", "(k)?"),
    ("mysql", "select concat(order_id, '-', status) as k from orders", "(k)?"),
    ("snowflake", "select order_id || '-' || status as k from orders", "(k)?"),
    ("postgres", "select concat(order_id, '-', status) as k from orders", "unknown"),
    ("duckdb", "select concat(order_id, '-', status) as k from orders", "unknown"),
    ("tsql", "select concat(order_id, '-', status) as k from orders", "unknown"),
    ("oracle", "select order_id || '-' || status as k from orders", "unknown"),
    ("snowflake", "select concat_ws('-', order_id, status) as k from orders", "unknown"),
    ("spark", "select concat_ws('-', customer_id, email) as k from customers", "unknown"),
    # every part non-NULL: injective (under the concat assumption) and never NULL
    ("postgres", "select concat(order_id, '-', line_no) as k from order_items", "(k)"),
    ("duckdb", "select concat(order_id, '-', line_no) as k from order_items", "(k)"),
    ("snowflake", "select concat_ws('-', order_id, line_no) as k from order_items", "(k)"),
    ("bigquery", "select concat(order_id, '-', line_no) as k from order_items", "(k)"),
    # NOT NULL facts from filters and COALESCE count
    ("bigquery", "select concat(order_id, '-', status) as k from orders where status is not null", "(k)"),
    ("postgres", "select concat(order_id, '-', status) as k from orders where status is not null", "(k)"),
    ("snowflake", "select concat_ws('-', order_id, coalesce(status, '~')) as k from orders", "(k)"),
    ("postgres", "select concat(order_id, '-', coalesce(status, '~')) as k from orders", "(k)"),
    # an empty or NULL separator separates nothing
    ("snowflake", "select concat_ws('', order_id, line_no) as k from order_items", "unknown"),
]


@pytest.mark.parametrize("dialect,sql,expected", CONCAT_NULLS)
def test_concatenated_key_and_nulls(g, dialect, sql, expected):
    assert g.grain(sql, dialect) == expected


@pytest.mark.parametrize(
    "dialect,sql,nullable",
    [
        ("bigquery", "select concat(order_id, '-', status) as k from orders", ["k"]),
        ("snowflake", "select order_id || '-' || status as k from orders", ["k"]),
        ("bigquery", "select concat(order_id, '-', line_no) as k from order_items", []),
        ("bigquery", "select concat(order_id, '-', status) as k from orders where status is not null", []),
        # CONCAT that skips NULLs is never NULL while one part is never NULL
        ("postgres", "select concat(order_id, '-', status) as k from orders", []),
    ],
)
def test_nullable_key_columns(g, dialect, sql, nullable):
    assert g(sql, dialect).rel.nullable(["k"]) == nullable


def test_merge_key_built_from_nullable_concat_is_flagged(g):
    """Stellar's trust_lines_current: a CONCAT surrogate key over nullable columns used as unique_key."""
    from grainlint.diagnostics import nullable_key

    sql = """
    with current_tls as (
        select o.order_id, o.status, concat(o.order_id, '-', o.status) as unique_id
        from orders o
        qualify row_number() over (partition by o.order_id, o.status order by o.created_at desc) = 1
    )
    select order_id, status, unique_id from current_tls
    """
    a = g(sql, "bigquery")
    assert a.grain == "(order_id) | (unique_id)?"
    d = nullable_key(a.rel, ["unique_id"])
    assert d is not None
    assert d.code == "GL08"
    assert d.severity == "warning"
    assert "unique_id" in d.message
    assert "MERGE" in d.message
    assert nullable_key(a.rel, ["order_id"]) is None


# dbt_utils.generate_surrogate_key on Trino: lower(to_hex(md5(to_utf8(...)))).  sqlglot reads md5() as a
# binary digest and lower(to_hex()) as one function; to_utf8 is exactly injective.
TRINO_SK = (
    "lower(to_hex(md5(to_utf8(cast(coalesce(cast(order_id as varchar), '_dbt_utils_surrogate_key_null_') || '-' || "
    "coalesce(cast(line_no as varchar), '_dbt_utils_surrogate_key_null_') as varchar)))))"
)
TRINO = [
    (f"select {TRINO_SK} as sk, qty from order_items", "(sk)"),
    ("select to_hex(md5(to_utf8(cast(order_id as varchar)))) as sk from orders", "(sk)"),
    ("select to_hex(sha1(to_utf8(cast(order_id as varchar)))) as sk from orders", "(sk)"),
    ("select to_utf8(cast(order_id as varchar)) as b from orders", "(b)"),
    # a hash that leaves part of the key out identifies nothing
    ("select lower(to_hex(md5(to_utf8(cast(order_id as varchar))))) as sk, qty from order_items", "unknown"),
]


@pytest.mark.parametrize("sql,expected", TRINO)
def test_surrogate_keys_on_trino(g, sql, expected):
    assert g.grain(sql, "trino") == expected
    assert g.grain(sql, "trino", options=Options.strict()) == "unknown"
