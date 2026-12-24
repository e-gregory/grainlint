"""A column selected twice under ROLLUP / CUBE / GROUPING SETS.

Named in two ways (by position, by alias, by column), it is grouped by twice: the two output
columns are NULL in different rows, in PostgreSQL as in DuckDB.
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
    a = Analyzer(Catalog.from_dict({}), "duckdb").analyze(sql)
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


@pytest.mark.parametrize("group", ["rollup (b, c)", "grouping sets ((b), (t.b), ())", "grouping sets ((2), ())", "1, 2"])
def test_a_column_grouped_by_in_one_way_equals_its_copy(con, group):
    sql = f"select distinct b as p, b as q from t group by {group}"
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert {frozenset(k.cols) for k in a.rel.keys} == {frozenset("p"), frozenset("q")}


def test_the_nightly_seed_that_found_it():
    assert run_seed(473270)[0] == []
