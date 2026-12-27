"""Claims about grouping columns under ROLLUP / CUBE / GROUPING SETS.

A column named in two ways (by position, by alias, by column) is grouped by twice: two output columns
showing it are NULL in different rows, in PostgreSQL as in DuckDB.
"""

from __future__ import annotations

import duckdb
import pytest

from grainlint import Analyzer, Catalog
from tests.support.oracle import check_query
from tests.support.runner import run_seed


@pytest.fixture(scope="module")
def con():
    c = duckdb.connect()
    c.execute("create table t as select * from (values (1, 1), (2, 1), (2, 3), (null, 5)) v(b, c)")
    yield c
    c.close()


def analyze(sql: str):
    a = Analyzer(Catalog.from_dict({"t": {"columns": ["b", "c"]}}), "duckdb").analyze(sql)
    assert not a.error
    return a


@pytest.mark.parametrize("distinct", ["", "distinct "])
@pytest.mark.parametrize(
    "tail",
    [
        "grouping sets ((2), (b))",
        "grouping sets ((1), (2))",
        "grouping sets ((p), (q))",
        "grouping sets ((1, c), (b), ())",
        "rollup (1, 2)",
        "cube (b, 2)",
        "b, rollup (1)",
        "grouping sets ((2), (b)) having b is not null",
        "grouping sets ((1), (2)) having p = 2",
        "grouping sets ((1), (2)) qualify row_number() over (partition by q order by 1) = 1",
    ],
)
def test_a_column_grouped_by_in_two_ways_is_two_columns(con, distinct, tail):
    sql = f"select {distinct}b as p, b as q from t group by {tail}"
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert not any(k.cols in ({"p"}, {"q"}) for k in a.rel.keys)


def test_one_output_column_may_be_null_where_having_says_it_is_not(con):
    sql = "select b as q from t group by grouping sets ((1), (b)) having b is not null"
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert "q" not in a.rel.props.notnull


@pytest.mark.parametrize(
    "group", ["rollup (b, c)", "grouping sets ((b), (t.b), ())", "grouping sets ((2), ())", "1, 2"]
)
def test_a_column_grouped_by_in_one_way_equals_its_copy(con, group):
    sql = f"select distinct b as p, b as q from t group by {group}"
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert {frozenset(k.cols) for k in a.rel.keys} == {frozenset("p"), frozenset("q")}


@pytest.mark.parametrize(
    "sql",
    [
        # positions count the columns of the star
        "select *, b as q from t group by grouping sets ((1, 2), (3, 2))",
        "select distinct t.*, b as q from t group by rollup (1, 2, 3)",
        # facts about the two grouping columns must not be combined
        "select distinct on (p) b as p from t group by grouping sets ((1), (b)) having b is null",
        (
            "select b as p from t group by grouping sets ((p), (b)) having b is null "
            "qualify row_number() over (partition by p order by p) = 1"
        ),
        "select b as p, c as s from t group by grouping sets ((s, b), (c)) having b is not distinct from s and c is null",
        # expressions over them
        "select b as p, b + 1 as x, p + 1 as y from t group by grouping sets ((1), (2))",
        "select b as p, b as q, p is null as x, q is null as y from t group by grouping sets ((p), (q))",
        "select c as p, c + 1 as q, p + 1 as r from t group by grouping sets ((c), (q))",
        # an expression that is not NULL says nothing of a column that the subtotal row made NULL
        "select b as p, b + 1 as q from t group by grouping sets ((1), (2)) having b + 1 is not null",
        "select b as p, b + 1 as q from t group by rollup (b + 1, b) having b + 1 = 3",
        # a constant is NULL in the subtotal rows too
        "select 1 as q, b as p from t group by grouping sets ((1, 2), (2)) having p is not distinct from q",
    ],
)
def test_claims_hold(con, sql):
    assert check_query(con, sql, analyze(sql)) == []


def test_an_aggregate_that_is_never_null_stays_so():
    a = analyze("select b as p, b as q, count(*) as n from t group by grouping sets ((1), (2))")
    assert a.rel.props.notnull == {"n"}


def test_parts_of_one_column_are_separate_grouping_columns(con):
    sql = (
        "select b % 2 as p, b // 2 as q, row_number() over (partition by b % 2, b // 2 order by sum(c)) as rn "
        "from t group by rollup (1, 2)"
    )
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert [k.cols for k in a.rel.keys] == [{"p", "q", "rn"}]


def test_a_subquery_in_a_subtotal_is_reported_once():
    item = "(select max(x.c) from t x join t y on x.b = y.b)"
    a = analyze(f"select {item} as m, c from t group by rollup (1, 2)")
    assert len(a.selects) == 2  # the query and its subquery


def test_the_nightly_seed_that_found_it():
    assert run_seed(473270)[0] == []
