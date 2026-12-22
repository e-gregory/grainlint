"""Hold grainlint's claims about one model's SQL against a database that has the model's inputs.

``check_joins`` tests each join grainlint calls unique on a side: rerun the FROM clause up to
that join, turned into an outer join that keeps every row of the other side, and count. A side
is unique on the join key exactly when the outer join has as many rows as the side it keeps:

* ``right_unique``  ``count(L LEFT JOIN R) == count(L)``, ``L`` the relations joined before it
* ``left_unique``   ``count(L RIGHT JOIN R) == count(R)``

The WHERE clause, grouping and everything after the join are left out: they come after the
join and cannot make it unique. ``check_ctes`` materialises every CTE and checks its inferred
keys, NOT NULLs and dependencies with the oracle used for random data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import duckdb
from sqlglot import exp

from grainlint import Analysis
from grainlint.sqlparse import parse, position

from .oracle import Violation, check_relation


@dataclass
class JoinCheck:
    scope: str
    line: int | None
    right: str
    claim: str  # right_unique | left_unique
    holds: bool
    detail: str

    def __str__(self) -> str:
        return f"{self.scope} line {self.line} join {self.right}: {self.claim} {'holds' if self.holds else 'FAILS'} ({self.detail})"


def _root(sql: str, dialect: str) -> exp.Expression:
    trees: list[exp.Expression] = [t for t in parse(sql, dialect) if t is not None]
    return trees[-1]


def _joins_by_start(root: exp.Expression) -> dict[int, exp.Join]:
    out: dict[int, exp.Join] = {}
    for j in root.find_all(exp.Join):
        pos = position(j) if "start" in j.meta else position(j.this)
        if pos is not None:
            out[pos[0]] = j
    return out


def _count(con: duckdb.DuckDBPyConnection, query: exp.Expression, dialect: str) -> int:
    row = con.execute(query.sql(dialect)).fetchone()
    return int(row[0]) if row else 0


def _with_ctes(select: exp.Select, root: exp.Expression) -> exp.Select:
    ctes = root.args.get("with_")
    if ctes is not None and select is not root:
        select.set("with_", ctes.copy())
    return select


def _from_through(select: exp.Select, upto: int, side: str | None) -> exp.Select:
    """``select count(*)`` over the FROM clause of ``select`` and its first ``upto`` joins; the last
    of them made a ``side`` outer join (None: leave the joins as written)."""
    out = exp.Select(expressions=[exp.Count(this=exp.Star())])
    out.set("from_", select.args["from_"].copy())
    joins = [j.copy() for j in (select.args.get("joins") or [])[:upto]]
    if side and joins:
        last = joins[-1]
        last.set("side", side)
        last.set("kind", None)
    out.set("joins", joins)
    return out


def check_joins(
    con: duckdb.DuckDBPyConnection, sql: str, analysis: Analysis, dialect: str = "duckdb"
) -> list[JoinCheck]:
    root = _root(sql, dialect)
    nodes = _joins_by_start(root)
    out: list[JoinCheck] = []
    for ji in analysis.joins:
        if ji.kind not in ("inner", "left", "right", "full", "join") or ji.start is None:
            continue
        claims = [c for c, v in (("right_unique", ji.right_unique), ("left_unique", ji.left_unique)) if v is True]
        node = nodes.get(ji.start)
        if not claims or node is None or not isinstance(node.parent, exp.Select):
            continue
        if not isinstance(node.this, (exp.Table, exp.Subquery)) or node.args.get("method"):
            continue  # UNNEST, LATERAL, ASOF and the like
        select = node.parent
        joins = select.args.get("joins") or []
        idx = next(i for i, j in enumerate(joins) if j is node)
        for claim in claims:
            if claim == "right_unique":
                joined = _count(con, _with_ctes(_from_through(select, idx + 1, "LEFT"), root), dialect)
                kept = _count(con, _with_ctes(_from_through(select, idx, None), root), dialect)
            else:
                joined = _count(con, _with_ctes(_from_through(select, idx + 1, "RIGHT"), root), dialect)
                alone = exp.Select(expressions=[exp.Count(this=exp.Star())]).from_(node.this.copy())
                kept = _count(con, _with_ctes(alone, root), dialect)
            out.append(JoinCheck(ji.scope, ji.line, ji.right_name, claim, joined == kept,
                                 f"{joined} rows after the outer join, {kept} rows kept"))  # fmt: skip
    return out


def check_ctes(con: duckdb.DuckDBPyConnection, sql: str, analysis: Analysis,
               dialect: str = "duckdb") -> list[tuple[str, Violation]]:  # fmt: skip
    """The inferred facts of every CTE, checked on its rows."""
    root = _root(sql, dialect)
    ctes = root.args.get("with_")
    if ctes is None:
        return []
    names = {c.alias_or_name.lower() for c in ctes.expressions}
    out: list[tuple[str, Violation]] = []
    for s in analysis.selects:
        if s.kind != "cte" or s.name.lower() not in names or not (s.rel.props.keys or s.rel.props.notnull):
            continue
        query: Any = exp.select("*").from_(s.name)
        query.set("with_", ctes.copy())
        con.execute(f"create or replace temp table _grainlint_cte as {query.sql(dialect)}")
        out += [(s.name, v) for v in check_relation(con, "_grainlint_cte", s.rel)]
    return out
