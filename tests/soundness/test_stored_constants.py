"""Constants of incremental models, checked on tables that several runs have written.

``_stored`` keeps a column that every run writes as the same literal as a constant of the
table, and T-UNIONALL uses such columns (one, or several together) to tell the branches of a
UNION ALL apart.  Here incremental models are run the way dbt runs them (a full refresh, then
incremental runs that merge on the ``unique_key`` or append) over random source data, and
every fact claimed for each table and for the union of the tables is checked on the rows.
"""

from __future__ import annotations

import random

import duckdb
import pytest

from grainlint.dbt import analyze_manifest
from tests.dbt.mini import Mini
from tests.support.oracle import check_relation

pytestmark = pytest.mark.dbt

SELECT = "select {consts}, tx, idx, amount, loaded_at from src_{i}"
DEDUP = " qualify row_number() over (partition by tx, idx order by loaded_at desc, amount) = 1"
#: (project, version) of each model; the last entry of a scenario may repeat an earlier one
SCENARIOS = {
    "one column is enough": [("'a'", "1"), ("'b'", "1"), ("'c'", "1")],
    "only the pair tells them apart": [("'a'", "1"), ("'a'", "2"), ("'b'", "1"), ("'b'", "2")],
    "two models agree": [("'a'", "1"), ("'a'", "2"), ("'a'", "1")],
    "two spellings of one value": [("'a'", "1"), ("'a'", "1.0")],
}


def build(consts: list[tuple[str, str]], merge: bool) -> Mini:
    m = Mini()
    for i, (project, version) in enumerate(consts):
        m.source("raw", f"src_{i}", ["tx", "idx", "amount", "loaded_at"])
        sql = SELECT.format(consts=f"{project} as project, {version} as version", i=i).replace(
            f"src_{i}", f'"raw"."raw"."src_{i}"'
        )
        sql += "{% if is_incremental() %} where loaded_at > 1{% endif %}" + (DEDUP if merge else "")
        config = {"unique_key": ["tx", "idx"], "incremental_strategy": "merge"} if merge else {}
        m.model(f"t_{i}", sql, deps=[f"src_{i}"], compiled=False, materialized="incremental", config=config)
    union = " union all ".join(
        f'select project, version, tx, idx, amount from "db"."main"."t_{i}"' for i in range(len(consts))
    )
    m.model("u", union, deps=[f"t_{i}" for i in range(len(consts))])
    return m


def run(con: duckdb.DuckDBPyConnection, consts: list[tuple[str, str]], merge: bool, rng: random.Random) -> None:
    """A full refresh and two incremental runs of every model, then the union."""
    for i, (project, version) in enumerate(consts):
        con.execute(
            f"create or replace table t_{i} (project varchar, version double, tx int, idx int, amount int, loaded_at int)"
        )
        for batch in range(3):
            rows = [
                (rng.choice([1, 2, 3, None]), rng.choice([0, 1, None]), rng.randint(0, 9), batch)
                for _ in range(rng.randint(0, 6))
            ]
            con.execute(f"create or replace table src_{i} (tx int, idx int, amount int, loaded_at int)")
            if rows:
                con.executemany(f"insert into src_{i} values (?, ?, ?, ?)", rows)
            sql = SELECT.format(consts=f"{project} as project, {version} as version", i=i) + (DEDUP if merge else "")
            con.execute(f"create or replace temp table batch as {sql}")
            if merge:  # what a MERGE on (tx, idx) does: "=" never matches a NULL key
                con.execute(f"delete from t_{i} t using batch b where t.tx = b.tx and t.idx = b.idx")
            con.execute(f"insert into t_{i} select * from batch")
    union = " union all ".join(f"select project, version, tx, idx, amount from t_{i}" for i in range(len(consts)))
    con.execute(f"create or replace table u as {union}")


@pytest.mark.parametrize("merge", [True, False], ids=["merge", "append"])
@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_stored_constants_and_the_union_key_hold_on_data(scenario, merge):
    consts = SCENARIOS[scenario]
    pa = analyze_manifest(build(consts, merge).data)
    rng = random.Random(f"{scenario}/{merge}")
    for _ in range(60):
        con = duckdb.connect()
        run(con, consts, merge, rng)
        for name in [f"t_{i}" for i in range(len(consts))] + ["u"]:
            r = pa.by_name(name)
            assert r.status == "ok", r.error
            assert check_relation(con, name, r.known) == [], (name, r.known.describe())
        con.close()


def test_what_is_claimed():
    """The oracle above only says the claims are true; this says they are made."""

    def grains(scenario: str, merge: bool) -> tuple[dict[str, str], str]:
        pa = analyze_manifest(build(SCENARIOS[scenario], merge).data)
        t0 = pa.by_name("t_0").known
        return dict(t0.props.consts), pa.by_name("u").inferred.describe()

    assert grains("one column is enough", True) == ({"project": "'a'", "version": "1"}, "(idx, project, tx)?")
    assert grains("only the pair tells them apart", True) == (
        {"project": "'a'", "version": "1"},
        "(idx, project, tx, version)?",
    )
    assert grains("two models agree", True)[1] == "unknown"
    assert grains("two spellings of one value", True)[1] == "unknown"
    # appended tables keep their constants, and have no key to combine them with
    assert grains("only the pair tells them apart", False) == ({"project": "'a'", "version": "1"}, "unknown")
