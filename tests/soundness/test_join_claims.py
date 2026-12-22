"""Join cardinality claims, checked against data.

The grain checks elsewhere look at the *result* of a query.  A join label is
a claim about the join itself, and it is what people act on ("this join is
many-to-one, it cannot fan out"), so it is checked directly: for random
schemas, data and join conditions, count how many rows of the other side
each row actually matches.

* ``right_unique``  no left row matches two right rows
* ``left_unique``   no right row matches two left rows

and the label (many-to-one, one-to-many, ...) has to agree with those flags,
read from the side whose rows the join keeps.

Both two-table joins and the second join of a three-table chain are checked;
in the chain the left side is itself a join result, possibly NULL-extended.
"""

from __future__ import annotations

import random

import duckdb
import pytest

from grainlint import Analyzer, Catalog
from tests.support.fuzz import Table, load, random_schema

KINDS = ["join", "join", "left join", "right join", "full join"]


def condition(rng: random.Random, left: list[str], right: list[str]) -> str:
    conds = []
    for _ in range(rng.choice([1, 1, 1, 2, 2, 3])):
        op = "=" if rng.random() < 0.9 else "is not distinct from"
        conds.append(f"{rng.choice(left)} {op} {rng.choice(right)}")
    if rng.random() < 0.25:
        conds.append(f"{rng.choice(right)} = {rng.randint(0, 3)}")
    if rng.random() < 0.15:
        conds.append(f"{rng.choice(left)} = {rng.randint(0, 3)}")
    if rng.random() < 0.1:
        conds.append(f"{rng.choice(right)} is not null")
    return " and ".join(conds)


def refs(alias: str, t: Table) -> list[str]:
    return [f"{alias}.{c}" for c in t.cols]


def repeated(con, sql_from: str, by: list[str]) -> int:
    """How many groups of ``by`` (row identities of one side) occur more than once in the join."""
    cols = ", ".join(by)
    return con.execute(
        f"select count(*) from (select {cols} {sql_from} group by {cols} having count(*) > 1)"
    ).fetchone()[0]


def check_seed(seed: int) -> dict:
    rng = random.Random(seed)
    tables = random_schema(rng)
    con = duckdb.connect()
    load(con, tables, rng)
    an = Analyzer(Catalog.from_dict({t.name: t.spec() for t in tables if t.declared}), "duckdb")
    stats = {"joins": 0, "right_unique": 0, "left_unique": 0}
    for _ in range(12):
        a, b = rng.choice(tables), rng.choice(tables)
        k1 = rng.choice(KINDS)
        c1 = condition(rng, refs("l", a), refs("r", b))
        chain = f"{a.name} as l {k1} {b.name} as r on {c1}"
        three = rng.random() < 0.5
        c, c2 = None, ""
        if three:
            c = rng.choice(tables)
            k2 = rng.choice(KINDS)
            c2 = condition(rng, refs("l", a) + refs("r", b), refs("m", c))
            sql = f"select 1 as one from {chain} {k2} {c.name} as m on {c2}"
        else:
            sql = f"select 1 as one from {chain}"
        res = an.analyze(sql)
        assert res.error is None, f"{res.error}\n{sql}"
        joins = sorted(res.joins, key=lambda j: j.start or 0)
        assert len(joins) == (2 if three else 1), sql
        checks = [(joins[0], f"from {a.name} as l join {b.name} as r on {c1}", ["l.rowid"], ["r.rowid"])]
        if three:
            # the left side of the second join is the first join as written (outer rows included)
            checks.append((joins[1], f"from {chain} join {c.name} as m on {c2}", ["l.rowid", "r.rowid"], ["m.rowid"]))
        for j, sql_from, left_id, right_id in checks:
            stats["joins"] += 1
            where = f"seed {seed}\n{sql}\njoin: {j.cardinality} (left_unique={j.left_unique}, right_unique={j.right_unique})\n{j.message}"
            # The label and the two flags must tell the same story.  The label is read from
            # the side whose rows the join keeps, so for a RIGHT JOIN the roles swap.
            far_unique = j.left_unique if j.kind == "right" else j.right_unique
            if j.cardinality == "one_to_one":
                assert j.right_unique is True, where
                assert j.left_unique is True, where
            if j.cardinality == "many_to_one" and "single-row" not in j.message:
                assert far_unique is True, where
                assert j.severity == "info", where
            if j.cardinality in ("one_to_many", "many_to_many"):
                assert far_unique is not True, where
                assert j.severity == "warning" or "single-row" in j.message, where
            if j.cardinality == "unknown":
                assert far_unique is None or (j.left_unique is None or j.right_unique is None), where
            if j.right_unique is True:
                stats["right_unique"] += 1
                n = repeated(con, sql_from, left_id)
                assert n == 0, (
                    f"{n} left row(s) match several right rows, but the join was called right-unique\n{where}"
                )
            if j.left_unique is True:
                stats["left_unique"] += 1
                n = repeated(con, sql_from, right_id)
                assert n == 0, f"{n} right row(s) match several left rows, but the join was called left-unique\n{where}"
    con.close()
    return stats


@pytest.mark.parametrize("lo", range(0, 200, 25))
def test_join_cardinality_claims_hold_on_data(lo):
    total = {"joins": 0, "right_unique": 0, "left_unique": 0}
    for seed in range(lo, lo + 25):
        for k, v in check_seed(seed).items():
            total[k] += v
    # enough positive claims were made for the check to mean something
    assert total["joins"] >= 300
    assert total["right_unique"] >= 30, total
    assert total["left_unique"] >= 30, total


def test_the_check_can_fail():
    """A join on a non-unique column really does repeat rows in this data (the check has teeth)."""
    hits = 0
    for seed in range(40):
        rng = random.Random(seed)
        tables = random_schema(rng)
        con = duckdb.connect()
        load(con, tables, rng)
        a, b = tables[0], tables[1]
        hits += bool(
            repeated(con, f"from {a.name} as l join {b.name} as r on l.{a.cols[0]} = r.{b.cols[-1]}", ["l.rowid"])
        )
        con.close()
    assert hits >= 10
