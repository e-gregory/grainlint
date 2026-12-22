"""Unit tests for parsing with source positions and for error reporting."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlglot import exp

from grainlint.sqlparse import SqlError, _tidy, line_col, parse, parse_one, position

SQL = """with o as (
    select order_id, customer_id from orders
)
select o.order_id, c.name
from o
left join customers c on c.customer_id = o.customer_id
join payments p
  on p.order_id = o.order_id
"""


def text_at(sql: str, node) -> str:
    pos = position(node)
    assert pos is not None
    lo, hi = pos
    return sql[lo : hi + 1]  # end is inclusive


def test_every_select_is_stamped_with_its_keyword():
    tree = parse_one(SQL)
    selects = list(tree.find_all(exp.Select))
    assert len(selects) == 2
    for s in selects:
        assert text_at(SQL, s).lower() == "select"
    lines = sorted(line_col(SQL, position(s)[0]) for s in selects)
    assert lines == [(2, 5), (4, 1)]


def test_every_join_is_stamped_where_it_starts():
    joins = list(parse_one(SQL).find_all(exp.Join))
    assert [text_at(SQL, j).lower() for j in joins] == ["left", "join"]
    assert [line_col(SQL, position(j)[0]) for j in joins] == [(6, 1), (7, 1)]


def test_comma_joins_have_a_position_too():
    sql = "select * from a, b where a.x = b.x"
    (j,) = parse_one(sql).find_all(exp.Join)
    pos = position(j)
    assert pos is not None
    lo, _ = pos
    assert sql[lo:].startswith(", b")


def test_set_operation_branches_have_positions():
    sql = "select a from t\nunion all\nselect a from u"
    tree = parse_one(sql)
    assert isinstance(tree, exp.Union)
    assert line_col(sql, position(tree)[0]) == (1, 1)
    assert sorted(line_col(sql, position(s)[0]) for s in tree.find_all(exp.Select)) == [(1, 1), (3, 1)]


def test_position_falls_back_to_the_identifiers_inside_a_node():
    sql = "select t.amount + t.tax as total from t"
    tree = parse_one(sql)
    assert isinstance(tree, exp.Select)
    col = tree.selects[0]
    assert text_at(sql, col) == "t.amount + t.tax as total"
    assert position(None) is None
    assert position(exp.Literal.number(1)) is None


@pytest.mark.parametrize(
    "sql, offset, want",
    [
        ("abc", 0, (1, 1)),
        ("abc", 2, (1, 3)),
        ("a\nbc", 2, (2, 1)),
        ("a\nbc", 3, (2, 2)),
        ("a\n\nb", 3, (3, 1)),
        ("", 0, (1, 1)),
    ],
)
def test_line_col(sql, offset, want):
    assert line_col(sql, offset) == want


@given(st.text(alphabet="ab \n", max_size=40), st.data())
def test_line_col_inverts_to_the_same_offset(sql, data):
    offset = data.draw(st.integers(0, len(sql)))
    line, col = line_col(sql, offset)
    lines = sql.split("\n")
    assert sum(len(x) + 1 for x in lines[: line - 1]) + col - 1 == offset
    assert 1 <= col <= len(lines[line - 1]) + 1


def test_scripts_parse_to_one_tree_per_statement():
    trees = parse("create table t as select 1 as a; select a from t;")
    assert [type(t).__name__ for t in trees] == ["Create", "Select"]
    assert isinstance(parse_one("select 1; select 2"), exp.Select)


@pytest.mark.parametrize("sql", ["", "   ", "-- just a comment", ";"])
def test_nothing_to_parse(sql):
    assert parse(sql) == []
    with pytest.raises(SqlError, match="no SQL statement"):
        parse_one(sql)


def test_dialects_change_what_parses():
    bq = "select * from `proj.ds.orders`, unnest(items) as item"
    assert parse_one(bq, "bigquery").find(exp.Unnest) is not None
    sf = "select v:customer.id::int as id from raw, lateral flatten(input => v:items) f"
    assert parse_one(sf, "snowflake") is not None
    with pytest.raises(ValueError, match="no_such_dialect"):
        parse_one("select 1", "no_such_dialect")


# -------------------------------------------------------------------- errors
@pytest.mark.parametrize(
    "sql, fragment, line",
    [
        ("select a from", "the end of the query", 1),
        ("select a,\nfrom t where", "incomplete WHERE clause", 2),
        ("select (a from t", "Expecting )", 1),
        ("select a from t join", "the end of the query", 1),
    ],
)
def test_parse_errors_are_readable_and_located(sql, fragment, line):
    with pytest.raises(SqlError) as e:
        parse_one(sql)
    msg = str(e.value)
    assert fragment in msg, msg
    assert "<Token" not in msg
    assert "TokenType" not in msg
    assert "<class" not in msg
    assert e.value.line == line
    assert e.value.col is not None
    assert f"(line {e.value.line}, col {e.value.col})" in msg


def test_unterminated_string_is_a_parse_error():
    with pytest.raises(SqlError):
        parse_one("select 'abc from t")


def test_very_deep_nesting_is_reported_not_crashed():
    sql = "select " + "(" * 3000 + "1" + ")" * 3000
    with pytest.raises(SqlError, match="nested too deeply"):
        parse_one(sql)
    assert parse_one("select " + "(" * 20 + "1" + ")" * 20) is not None


def test_tidy_rewrites_token_dumps():
    raw = (
        "Expecting ) but got <Token token_type: <TokenType.FROM: 'FROM'>, text: from, line: 1, col: 14, "
        "start: 10, end: 13, comments: []>."
    )
    assert _tidy(raw) == "Expecting ) but got 'from'"
    eof = "Unexpected token <Token token_type: TokenType.SENTINEL, text: , line: 1, col: 5, start: 4, end: 4, comments: []>"
    assert _tidy(eof) == "Unexpected token the end of the query"
    assert (
        _tidy("Required keyword: 'this' missing for <class 'sqlglot.expressions.Where'>") == "incomplete WHERE clause"
    )
    assert _tidy("Something else.") == "Something else"


WORDS = [
    "select",
    "from",
    "where",
    "join",
    "on",
    "group",
    "by",
    "a",
    "b",
    "t",
    "u",
    ",",
    "(",
    ")",
    "=",
    "1",
    "'x'",
    "*",
    "as",
    "union",
    "all",
    "with",
    "\n",
]


@settings(max_examples=300, deadline=None)
@given(st.lists(st.sampled_from(WORDS), max_size=14).map(" ".join))
def test_any_token_soup_either_parses_or_raises_sqlerror(sql):
    try:
        trees = parse(sql)
    except SqlError as e:
        message = str(e)
        assert message
        assert "<Token" not in message
    else:
        for t in trees:
            for node in t.find_all(exp.Select, exp.Join):
                pos = position(node)
                if pos is not None:
                    assert 0 <= pos[0] <= pos[1] < len(sql)


# GoogleSQL aggregate filter: COUNT(DISTINCT x WHERE cond)
AGG_WHERE = (
    "select feed_key, count(distinct trip_key where is_flex = true) as n_flex,\n"
    "  coalesce(count(distinct trip_key where is_demand = true), 0) as n_demand, sum(hours where is_flex) as h\n"
    "from trips group by feed_key"
)


def test_bigquery_aggregate_where_is_read_as_a_conditional_argument():
    tree = parse_one(AGG_WHERE, "bigquery")
    counts = list(tree.find_all(exp.Count))
    assert len(counts) == 2
    for c in counts:
        (arg,) = c.this.expressions  # DISTINCT IF(cond, x, NULL)
        assert isinstance(arg, exp.If)
        assert arg.args["true"].name == "trip_key"
        assert isinstance(arg.args["false"], exp.Null)
    assert isinstance(tree.find(exp.Sum).this, exp.If)
    # identifiers keep their source positions
    (ident,) = [i for i in tree.find_all(exp.Identifier) if i.name == "is_demand"]
    assert AGG_WHERE[ident.meta["start"] : ident.meta["end"] + 1] == "is_demand"


def test_bigquery_aggregate_where_keeps_order_by_and_limit():
    tree = parse_one("select array_agg(x where y > 0 order by z limit 3) from t", "bigquery")
    assert "IF(y > 0, x, NULL) ORDER BY z LIMIT 3" in tree.sql("bigquery")


def test_bigquery_aggregate_where_grain(g):
    a = g(AGG_WHERE, "bigquery")
    assert a.error is None
    assert a.grain == "(feed_key)"


@pytest.mark.parametrize("dialect", [None, "snowflake", "duckdb", "postgres", "trino"])
def test_aggregate_where_is_bigquery_only(dialect):
    with pytest.raises(SqlError):
        parse(AGG_WHERE, dialect)


@pytest.mark.parametrize(
    "sql",
    [
        "select 'count(distinct x where y)' as s from t",  # a string literal is not rewritten
        "select exists(select 1 from u where u.a = t.a) as e from t",  # a subquery's WHERE is untouched
    ],
)
def test_aggregate_where_leaves_other_text_alone(sql):
    assert parse_one(sql, "bigquery").sql("bigquery") == parse_one(sql, None).sql("bigquery")


@pytest.mark.parametrize("sql", ["select count(distinct x, y where z) from t", "select f(x where) from t"])
def test_aggregate_where_that_is_not_understood_is_still_a_parse_error(sql):
    with pytest.raises(SqlError):
        parse(sql, "bigquery")
