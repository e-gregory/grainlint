"""Executable soundness oracle.

Runs a query in DuckDB over data that satisfies the declared constraints and
checks that every fact grainlint inferred about the result actually holds:

* strict keys   no two rows agree on the key (NULLs compare equal)
* lax keys      no two rows agree on the key among rows where it is non-NULL
* NOT NULL      no NULLs in columns claimed non-NULL
* FDs           strict / lax functional dependencies, including ``nn_rhs``
* constants     columns claimed constant hold one value
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from grainlint.props import ALL

if TYPE_CHECKING:
    import duckdb

    from grainlint import Analysis, RelType


@dataclass
class Violation:
    kind: str
    detail: str

    def __str__(self) -> str:
        return f"{self.kind}: {self.detail}"


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def check_relation(con: duckdb.DuckDBPyConnection, table: str, rel: RelType) -> list[Violation]:
    """Check every claim in ``rel`` against the rows of ``table``."""
    out: list[Violation] = []
    actual = [r[0].lower() for r in con.execute(f"select column_name from (describe {table})").fetchall()]
    if not rel.open and list(rel.columns) != actual:
        out.append(Violation("columns", f"claimed {list(rel.columns)} but result has {actual}"))
        return out
    have = set(actual)
    total = con.execute(f"select count(*) from {table}").fetchone()[0]
    p = rel.props

    for k in p.keys:
        if ALL in k.cols:
            n = con.execute(f"select count(*) from (select distinct * from {table})").fetchone()[0]
            if n != total:
                out.append(Violation("key", f"rows are not distinct ({total} rows, {n} distinct)"))
            continue
        if not k.cols <= have:
            out.append(Violation("key", f"key {sorted(k.cols)} uses columns missing from the result {actual}"))
            continue
        if not k.cols:
            if total > 1:
                out.append(Violation("key", f"claimed single row but result has {total} rows"))
            continue
        cols = ", ".join(q(c) for c in sorted(k.cols))
        where = "" if k.strict else " where " + " and ".join(f"{q(c)} is not null" for c in sorted(k.cols))
        dup = con.execute(
            f"select count(*) from (select {cols} from {table}{where} group by {cols} having count(*) > 1)"
        ).fetchone()[0]
        if dup:
            out.append(
                Violation(
                    "key",
                    f"{'strict' if k.strict else 'lax'} key {sorted(k.cols)} has {dup} duplicated value(s); basis={sorted(k.basis)}",
                )
            )

    for c in p.notnull:
        if c not in have:
            continue
        n = con.execute(f"select count(*) from {table} where {q(c)} is null").fetchone()[0]
        if n:
            out.append(Violation("notnull", f"column {c} claimed NOT NULL but has {n} NULL(s)"))

    for c, v in p.consts.items():
        if c not in have:
            continue
        n = con.execute(f"select count(*) from (select distinct {q(c)} from {table})").fetchone()[0]
        if n > 1:
            out.append(Violation("const", f"column {c} claimed constant ({v}) but has {n} distinct values"))

    for fd in p.fds:
        if not (fd.lhs | fd.rhs) <= have:
            continue
        where = ""
        if fd.lax:
            where = " where " + " and ".join(f"{q(c)} is not null" for c in sorted(fd.lhs))
        lhs = ", ".join(q(c) for c in sorted(fd.lhs))
        rhs = ", ".join(q(c) for c in sorted(fd.rhs))
        if fd.lhs:
            sql = (
                f"select count(*) from (select {lhs} from (select distinct {lhs}, {rhs} from {table}{where}) "
                f"group by {lhs} having count(*) > 1)"
            )
            bad = con.execute(sql).fetchone()[0]
        else:
            bad = con.execute(f"select count(*) from (select distinct {rhs} from {table})").fetchone()[0]
            bad = 1 if bad > 1 else 0
        if bad:
            out.append(
                Violation("fd", f"{'lax' if fd.lax else 'strict'} FD {sorted(fd.lhs)} -> {sorted(fd.rhs)} violated")
            )
        if fd.nn_rhs and fd.lhs:
            cond = " and ".join(f"{q(c)} is not null" for c in sorted(fd.lhs))
            anynull = " or ".join(f"{q(c)} is null" for c in sorted(fd.rhs))
            n = con.execute(f"select count(*) from {table} where ({cond}) and ({anynull})").fetchone()[0]
            if n:
                out.append(
                    Violation(
                        "fd-nn", f"FD {sorted(fd.lhs)} -> {sorted(fd.rhs)} claims non-NULL rhs but {n} row(s) have NULL"
                    )
                )
    return out


def check_query(con: duckdb.DuckDBPyConnection, sql: str, analysis: Analysis, name: str = "_result") -> list[Violation]:
    """Materialise ``sql`` and check the analysis of its final relation."""
    con.execute(f"create or replace temp table {name} as {sql}")
    return check_relation(con, name, analysis.rel)
