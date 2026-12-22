"""Scripts: DDL declares keys, CTAS / views register inferred grains for later statements."""

from grainlint import analyze


def test_ddl_primary_key_and_unique():
    sql = """
    create table t (id int primary key, email text unique, code text not null unique, x int);
    select * from t;
    """
    a = analyze(sql)
    assert a.grain == "(code) | (id) | (email)?"


def test_ddl_table_level_constraints():
    sql = """
    create table t (a int, b int, c int, d int not null, primary key (a, b), unique (c), unique (d));
    select a, b, c, d from t;
    """
    assert analyze(sql).grain == "(d) | (a, b) | (c)?"
    assert analyze(sql.replace("select a, b, c, d", "select a, c")).grain == "(c)?"


def test_ctas_registers_inferred_grain():
    sql = """
    create table orders (order_id int primary key, customer_id int, amount numeric);
    create table per_customer as select customer_id, sum(amount) total from orders group by 1;
    create view big as select * from per_customer where total > 100;
    select b.customer_id, o.order_id from big b join orders o on o.customer_id = b.customer_id;
    """
    a = analyze(sql)
    assert a.error is None
    assert {k: v.describe() for k, v in a.created.items()} == {
        "orders": "(order_id)",
        "per_customer": "(customer_id)",
        "big": "(customer_id)",
    }
    assert a.grain == "(order_id)"
    assert [j.cardinality for j in a.joins] == ["one_to_many"]


def test_create_or_replace_and_temp_tables():
    sql = """
    create or replace temporary table t as select distinct user_id from events;
    select * from t;
    """
    assert analyze(sql, dialect="snowflake").grain == "(user_id)"


def test_insert_select_is_analysed():
    a = analyze(
        "create table o (id int primary key, c int); create table p (id int, o_id int);"
        "insert into p select o.id, o.id from o join p on p.o_id = o.id"
    )
    assert a.error is None
    assert [j.cardinality for j in a.joins] == ["unknown"]


def test_last_query_wins():
    a = analyze("select 1 as x; select distinct user_id from events")
    assert a.grain == "(user_id)"


def test_parse_error_is_reported_not_raised():
    a = analyze("select order_id,\nfrom orders where (")
    assert a.error
    (i,) = a.issues
    assert i.code == "parse-error"
    assert i.line is not None
    assert a.grain == "unknown"


def test_empty_and_comment_only_input():
    for sql in ("", "   ", "-- nothing here\n"):
        a = analyze(sql)
        assert a.grain == "unknown"
        assert a.selects == []


def test_catalog_dict_shorthand():
    a = analyze("select id, v from t", catalog={"t": {"columns": ["id", "v"], "primary_key": ["id"]}})
    assert a.grain == "(id)"


def test_qualified_table_names_resolve_by_suffix():
    cat = {"analytics.orders": {"columns": ["order_id"], "primary_key": ["order_id"]}}
    assert analyze("select * from prod.analytics.orders", catalog=cat).grain == "(order_id)"
    assert analyze("select * from analytics.orders", catalog=cat).grain == "(order_id)"
    assert analyze("select * from orders", catalog=cat).grain == "unknown"
    assert analyze("select * from other.orders", catalog=cat).grain == "unknown"


def test_identifier_case_is_normalised():
    cat = {"Orders": {"columns": ["Order_ID"], "primary_key": ["ORDER_ID"]}}
    assert analyze("select ORDER_ID from ORDERS", catalog=cat, dialect="snowflake").grain == "(order_id)"


def test_to_dict_is_json_serialisable():
    import json

    a = analyze(
        "select o.order_id from orders o join c on c.id = o.c_id", catalog={"orders": {"primary_key": ["order_id"]}}
    )
    d = json.loads(json.dumps(a.to_dict()))
    assert d["grain"] == "unknown"
    assert d["selects"][0]["joins"][0]["cardinality"] == "unknown"
    assert all(not k.startswith("_") for k in d["selects"][0]["joins"][0])
