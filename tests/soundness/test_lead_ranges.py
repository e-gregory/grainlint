"""LEAD-built validity ranges, checked against data.

Ties on (p, lo), NULL lo and both NULL orderings are included.  A join ``r.lo <= l.v AND l.v < r.hi`` on ``hi = LEAD(lo) OVER (PARTITION BY p ORDER BY lo)``
plus ``r.p = l.p`` is labelled right-unique when the ranges provably do not overlap.  Here
random tables (with NULLs, ties where no key is declared, and many spellings of the window
and of the join condition) are joined in DuckDB, and every right-unique claim is checked by
counting how many rows of ``r`` each row of ``l`` matches.
"""

from __future__ import annotations

import itertools
import random
from typing import Any

import duckdb
import pytest

from grainlint import Analyzer, Catalog

WINDOWS = [
    "lead(d) over (partition by p order by d)",
    "lead(d, 1) over (partition by p order by d asc)",
    "lead(d, 1, 1000) over (partition by p order by d)",
    "lead(d, 1, x) over (partition by p order by d nulls first)",
    "lead(d) over (partition by p order by d, x)",
    "lead(d) over (partition by p order by d nulls last)",
    "lead(d) over (partition by p order by d asc nulls first)",
    "lead(d, 1, 1000) over (partition by p order by d nulls last)",
    "lead(d, 1, x) over (partition by p order by d nulls last)",
    # not consecutive ranges: never claimed
    "lead(d, 2) over (partition by p order by d)",
    "lead(d) over (partition by p order by d desc)",
    "lead(d) over (partition by x order by d)",
    "lead(d) over (partition by p order by x)",
    "lead(x) over (partition by p order by d)",
]
CONDITIONS = [
    "s.p = l.p and s.d <= l.v and l.v < s.hi",
    "l.p = s.p and l.v >= s.d and s.hi > l.v",
    "s.p = l.p and s.d < l.v and l.v < s.hi",
    "s.p = l.p and s.d <= l.v and (l.v < s.hi or s.hi is null)",
    "s.p = l.p and s.d <= l.v and (s.hi is null or s.hi > l.v)",
    "s.p = l.p and s.d <= l.v and l.v < s.hi and s.x > 1",
    "s.p = l.p and s.d <= l.v and l.v <= s.hi",
    "s.p = l.p and l.v between s.d and s.hi",
    "s.p = l.p and s.d <= l.v and (l.v <= s.hi or s.hi is null)",
    "s.d <= l.v and l.v < s.hi",
    "s.p = l.p and s.d <= l.v and l.x < s.hi",
    # the partition is not pinned (or pinned by something else): one range per partition at most
    "s.d <= l.v and (l.v < s.hi or s.hi is null)",
    "s.d < l.v and l.v < s.hi and s.x > 1",
    "s.x = l.x and s.d <= l.v and l.v < s.hi",
    "s.d <= l.v and l.v < s.hi and l.x > 2",
    "s.d <= l.v and l.v <= s.hi",
    "s.d <= l.v and l.x < s.hi",
]
KINDS = ["join", "left join"]


def load(con, rng: random.Random, unique: bool) -> None:
    con.execute("create or replace table r (p integer, d integer, x integer)")
    con.execute("create or replace table l (id integer, p integer, v integer, x integer)")
    pnull = rng.choice([0.0, 0.15, 0.3])
    seen: set = set()
    rows: list[tuple[int | None, ...]] = []
    for _ in range(rng.randint(5, 30)):
        row = (*(None if rng.random() < pnull else rng.randint(0, 4) for _ in range(2)), rng.randint(0, 6))
        if not unique and rows and rng.random() < 0.3:
            row = (*rows[-1][:2], rng.randint(0, 6))  # a tie on (p, d), NULLs included
        if unique and row[:2] in seen:
            continue
        seen.add(row[:2])
        rows.append(row)
    con.executemany("insert into r values (?, ?, ?)", rows)
    lrows = [(i, None if rng.random() < pnull else rng.randint(0, 4), None if rng.random() < pnull else rng.randint(-1, 6),
              rng.randint(0, 6)) for i in range(rng.randint(5, 30))]  # fmt: skip
    con.executemany("insert into l values (?, ?, ?, ?)", lrows)


@pytest.mark.parametrize("seed", range(9))
def test_lead_range_claims_hold_on_data(seed):
    rng = random.Random(seed)
    unique = seed % 3 != 0
    spec: dict[str, dict[str, Any]] = {
        "r": {"columns": ["p", "d", "x"]},
        "l": {"columns": ["id", "p", "v", "x"], "primary_key": ["id"]},
    }
    if unique:
        spec["r"]["keys"] = [["p", "d"]]
    an = Analyzer(Catalog.from_dict(spec), "duckdb")
    con = duckdb.connect()
    claims = per_part = 0
    for _ in range(3):
        load(con, rng, unique)
        for window, cond, kind in itertools.product(WINDOWS, CONDITIONS, KINDS):
            cte = f"with s as (select p, d, x, {window} as hi from r)"
            sql = f"{cte} select l.id, s.x from l {kind} s on {cond}"
            a = an.analyze(sql)
            assert a.error is None, a.error
            (j,) = a.joins
            if j.right_unique is True:
                claims += 1
                n = con.execute(
                    f"{cte} select count(*) from (select l.id from l join s on {cond} group by l.id having count(*) > 1)"
                ).fetchone()[0]
                assert n == 0, (
                    f"{n} rows of l match several ranges, but the join was called right-unique\n{sql}\n{j.message}"
                )
                if kind == "left join":
                    assert "(id)" in a.grain.split(" | "), (sql, a.grain)
            # T-LEAD-PART: the same join with the partition selected; (id, sp) is a key when the ranges
            # of one partition cannot overlap, whether or not the join pins the partition
            sql2 = f"{cte} select l.id, s.p as sp, s.x from l {kind} s on {cond}"
            a2 = an.analyze(sql2)
            if "(id, sp)" in a2.grain.split(" | "):
                per_part += 1
                n = con.execute(
                    f"select count(*) from (select id, sp from ({sql2}) group by id, sp having count(*) > 1)"
                ).fetchone()[0]
                assert n == 0, f"{n} (id, sp) pairs are repeated, but (id, sp) was called a key\n{sql2}"
    con.close()
    assert claims > 0  # the check has to have something to check, with and without a key on (p, d)
    assert per_part > 0


def test_a_closed_upper_bound_does_match_two_ranges():
    """Why ``v <= hi`` is not accepted: the boundary value is in two ranges."""
    con = duckdb.connect()
    con.execute("create table r as select * from (values (1, 1, 0), (1, 2, 0)) t(p, d, x)")
    con.execute("create table l as select * from (values (0, 1, 2, 0)) t(id, p, v, x)")
    cte = "with s as (select p, d, x, lead(d, 1, 1000) over (partition by p order by d) as hi from r)"
    closed = con.execute(f"{cte} select count(*) from l join s on s.p = l.p and s.d <= l.v and l.v <= s.hi").fetchone()[
        0
    ]
    half_open = con.execute(
        f"{cte} select count(*) from l join s on s.p = l.p and s.d <= l.v and l.v < s.hi"
    ).fetchone()[0]
    assert (closed, half_open) == (2, 1)
