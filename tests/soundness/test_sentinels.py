"""``COALESCE(x, <sentinel>)`` where the query itself has already written the sentinel into ``x``."""

from __future__ import annotations

import time

import duckdb
import pytest

from grainlint import Analyzer, Catalog
from tests.support.oracle import check_query
from tests.support.runner import run_seed

INNER = "select coalesce(b, -1) as k, c from t"


@pytest.fixture(scope="module")
def con():
    c = duckdb.connect()
    c.execute("create table t as select * from (values (1, 1), (2, 1), (3, 3), (null, 5)) v(b, c)")
    c.execute("create table u as select * from (values (1), (5), (7)) v(d)")
    yield c
    c.close()


def analyze(sql: str):
    cat: dict[str, dict[str, object]] = {
        "t": {"columns": ["b", "c"], "unique": [["b"]]},
        "u": {"columns": ["d"], "primary_key": ["d"]},
    }
    a = Analyzer(Catalog.from_dict(cat), "duckdb").analyze(sql)
    assert not a.error
    return a


@pytest.mark.parametrize(
    "source",
    [
        f"select z.k from u left join ({INNER}) z on z.c = u.d",
        "select coalesce(b, -1) as k from t group by rollup (1)",
        f"select k from ({INNER}) y union all select null",
        "select b as k from t union all (select -1 union all select null)",
        "select case when c = 1 then b when c = 3 then -1 end as k from t",
        f"select nullif(k, 2) as k from ({INNER}) y",
        f"select lag(k) over (order by c desc) as k from ({INNER}) y",
        f"select max(k) filter (c <> 3) as k from ({INNER}) y group by c",
        "select k from (values (-1), (null), (2)) v(k)",
        "select * from (values (-1), (null), (2)) v(k)",
        "select * replace (case when c = 1 then -1 end as b) from (select b, c, b as k from t) y",
    ],
)
@pytest.mark.parametrize("wrapped", ["coalesce({0}, -1)", "coalesce(cast({0} as varchar), '-1')"])
def test_a_sentinel_the_query_wrote_itself_can_collide(con, source, wrapped):
    col = "b" if "replace" in source else "k"
    sql = f"with z as ({source}) select distinct {col} as k, {wrapped.format(col)} as x from z"
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert not any(k.cols == {"x"} for k in a.rel.keys)


@pytest.mark.parametrize(
    "written, sentinel",
    [
        ("-1", "cast(-1 as bigint)"),
        ("cast(-1 as bigint)", "-1"),
        ("-1", "-1.0"),
        ("-1", "'-1'::int"),
        ("-1", "s"),
        ("(select -1)", "-1"),
    ],
)
def test_the_sentinel_may_be_spelled_differently(con, written, sentinel):
    sql = (
        f"with z as (select y.k from u left join (select coalesce(b, {written}) as k, c from t) y on y.c = u.d) "
        f"select distinct k, coalesce(k, {sentinel}) as x from z cross join (select -1 as s)"
    )
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert not any(k.cols == {"x"} for k in a.rel.keys)


@pytest.mark.parametrize(
    "source",
    [
        (
            "with recursive z as (select -1 as a, cast(null as int) as k, 0 as n "
            "union all select k, a, n + 1 from z where n < 1)"
        ),
        "with z as (select k from unnest([-1, null, 2]) as q(k))",
    ],
)
def test_other_ways_to_write_a_sentinel(con, source):
    sql = f"{source} select distinct k, coalesce(k, -1) as x from z"
    assert check_query(con, sql, analyze(sql)) == []


def test_a_long_chain_of_aliases_is_followed_once_each():
    chain = ", ".join(f"case when c = {i} then a{i - 1} else a{i - 1} end as a{i}" for i in range(1, 19))
    start = time.process_time()
    analyze(f"select b as a0, {chain} from t")
    assert time.process_time() - start < 1.5  # it doubles with every alias when each reference is followed


@pytest.mark.parametrize(
    "source, wrapped",
    [
        ("select b as k from t", "coalesce(k, -1)"),
        # another sentinel, another column, or no NULL left to replace
        (f"select z.k from u left join ({INNER}) z on z.c = u.d", "coalesce(k, -2)"),
        ("select b as k, coalesce(c, -1) as o from t", "coalesce(k, -1)"),
        (INNER, "coalesce(k, -1)"),
        # a literal that is no value of the column
        ("select cast(b as numeric(38, 0)) as k from t", "coalesce(k, 0)"),
        ("select round(b, 0) as k from t group by 1", "coalesce(k, 0)"),
        ("select k from (values (1, 0), (2, 1), (null, 2)) v(k, o)", "coalesce(k, 0)"),
        # dbt_utils.generate_surrogate_key over a surrogate key: a hash is not its sentinel
        (
            (
                "select z.k from u left join (select md5(coalesce(cast(b as varchar), '_null_')) as k, c from t) z "
                "on z.c = u.d"
            ),
            "md5(coalesce(cast(k as varchar), '_null_'))",
        ),
    ],
)
def test_the_assumption_is_still_made_elsewhere(con, source, wrapped):
    sql = f"with z as ({source}) select distinct k, {wrapped} as x from z"
    a = analyze(sql)
    assert check_query(con, sql, a) == []
    assert any(k.cols == {"x"} for k in a.rel.keys)


def test_the_nightly_seed_that_found_it():
    assert run_seed(85445)[0] == []
