"""Fan-out joins judged against the grain the author declared for the result.

A fan-out join is not a mistake when repeating rows is the point of the query: an order-lines
model joins orders to their lines.  What tells the two apart is the grain the result is meant
to have.  When that grain is declared (a dbt ``unique_key``, ``meta.grain``, a constraint, a
``unique`` test; ``--grain`` for plain SQL), each fan-out join is compared with it:

``matches``
    The rows the join produces are one per declared key, and they reach the result as they
    are.  The fan-out is how the query gets to its declared grain, so it is reported as
    information.  Exactly: the declared key is proven for the result, and no outer join
    fills it with NULLs that would leave rows without one; the part of it that comes from the SELECT that contains the join is proven there, without help from a
    number that SELECT gives its rows (``ROW_NUMBER()`` is unique whatever was joined); no window
    aggregate adds up the rows the join repeats; that SELECT does not group, aggregate or deduplicate (so
    the proof is about the joined rows, not about what a GROUP BY made of them); and its rows
    reach the result through SELECTs that do not group or deduplicate either.

``breaks``
    The declared key identifies one row of the side the join repeats, and it is not a key of
    the joined rows: the join is why the result is not one row per declared key.  It stays a
    warning and says so.

A join that breaks one declared grain is reported as that, whatever other declared grain it
matches: declarations that disagree are a finding, not a choice.  Anything else is left as it was.  In particular a declared key that is merely *not disproven*
(the result's grain is unknown) intends nothing, a fan-out that a later GROUP BY or
``ROW_NUMBER() = 1`` collapses is not "matched" by the grain that step produces, and a ``GL05``
double count is never touched: a declared grain says how many rows there should be, not that
counting a value twice is meant.

This is a statement of what the result is meant to be, checked against what the SQL does.
It is not a suppression: a declared grain that the join contradicts makes the finding louder.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .relation import norm

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from .analyzer import Analysis, JoinInfo, SelectInfo
    from .props import Props
    from .relation import RelType

__all__ = ["Declared", "breaks_grain", "judge_fanouts", "parse_grain"]

_FANOUT = ("one_to_many", "many_to_many", "cross")


@dataclass(frozen=True)
class Declared:
    """A grain somebody declared for the result of a query: its columns and where it was said."""

    columns: tuple[str, ...]
    source: str = "declared"

    @property
    def text(self) -> str:
        return f"({', '.join(self.columns)})"


def parse_grain(spec: str | Iterable[str], source: str = "declared") -> Declared | None:
    """``"order_id, sku"``, ``"(order_id, sku)"`` or a list of column names as a :class:`Declared`."""
    parts = spec.strip().strip("()").split(",") if isinstance(spec, str) else list(spec)
    cols = tuple(dict.fromkeys(norm(str(c).strip().strip('"`')) for c in parts if str(c).strip()))
    return Declared(cols, source) if cols else None


def judge_fanouts(a: Analysis, declared: Sequence[Declared], result: RelType | None = None) -> int:
    """Mark each fan-out join of ``a`` that matches or breaks a declared grain; returns how many match.

    ``result`` is the relation the declared grain is about, when that is not ``a.rel`` itself
    (a dbt incremental model: what both branches of the query prove).
    """
    final = result if result is not None else a.rel
    matched = 0
    if a.error or not declared:
        return 0
    status = {d: final.key_status(d.columns) for d in declared}
    # a key that an outer join fills with NULLs does not say "one row per key": the unmatched rows all have none
    proven = [d for d in declared if (st := status[d]) is not None and (st[0] == "strict" or not _padded(a, d))]
    traced = {d: _trace(a, d) for d in declared}
    try:
        summed = _summed_joins(a) if proven else set()
    except _TooManyWays:
        proven, summed = [], set()
    for s in a.selects:
        if not s.reaches_output:
            continue
        for j in s.joins:
            if j.cardinality not in _FANOUT or j.severity != "warning":
                continue
            # a declared grain the join breaks comes first: when two declarations disagree (a unique
            # test on one key, meta.grain on another), matching one does not excuse breaking the other
            broken = next(
                ((d, side) for d in declared if status[d] is None and (side := _broken_side(s, j, d, traced[d]))), None
            )
            if broken is not None:
                d, side = broken
                j.intent, j.declared = "breaks", d.source
                j.message += (
                    f"; this breaks the declared grain ({d.source}): {d.text} identifies one row of {side}, "
                    "and this join can repeat that row"
                )
                continue
            if id(j) in summed:
                continue
            hit = next((d for d in proven if _one_row_per(s, traced[d])), None)
            if hit is not None:
                j.intent, j.declared, j.severity = "matches", hit.source, "info"
                st = status[hit]
                nulls = "" if st is not None and st[0] == "strict" else " (where that is not NULL)"
                j.message += (
                    f"; intended: the result is one row per {hit.text}{nulls}, the declared grain ({hit.source})"
                )
                matched += 1
    return matched


def breaks_grain(a: Analysis, d: Declared, result: RelType) -> bool:
    """Does a fan-out join of ``a`` break ``d``, as :func:`judge_fanouts` would say?  Ask before that marks the joins."""
    if a.error or result.key_status(d.columns) is not None:
        return False
    traced = _trace(a, d)
    return any(
        s.reaches_output
        and j.cardinality in _FANOUT
        and j.severity == "warning"
        and _broken_side(s, j, d, traced) is not None
        for s in a.selects
        for j in s.joins
    )


# --------------------------------------------------------------------------- lineage

#: for each SELECT (by ``id``), one mapping per way its rows reach the result: declared column -> output
#: column of the SELECT.  A declared column that does not come from the SELECT unchanged is left out
_Traced = dict[int, list[dict[str, str]]]
#: a query read along more ways than this is not followed (nothing is claimed about it)
_MAX_WAYS = 500


class _TooManyWays(Exception):
    """A query that reads its own CTEs so often that following its columns is not worth the time."""


def _trace(a: Analysis, d: Declared) -> _Traced:
    """Follow the declared columns from the result back through the SELECTs that hand their rows on.

    By lineage, not by name: a CTE may well have a column of the same name that is another thing.
    """
    out: _Traced = {}
    by_fid = _by_fid(a)
    todo = [(a.out_fid, {c: c for c in d.columns})]
    seen = set()
    while todo:
        fid, names = todo.pop()
        way = (fid, frozenset(names.items()))
        if way in seen:
            continue
        seen.add(way)
        if len(seen) > _MAX_WAYS:
            return {}
        for q in by_fid.get(fid, ()):
            local = {c: _local(a, q, n) for c, n in names.items()}
            out.setdefault(id(q), []).append(local)
            if q.passes:
                todo += [(g, _of_source(q, alias, local)) for alias, g in q.feeds.items()]
    return out


def _by_fid(a: Analysis) -> dict[int, list[SelectInfo]]:
    out: dict[int, list[SelectInfo]] = {}
    for q in a.queries:
        out.setdefault(q.fid, []).append(q)
    return out


def _local(a: Analysis, q: SelectInfo, name: str) -> str:
    """The name ``q`` itself gives a column of its query: branches of a set operation line up by position."""
    names = a.setop_columns.get(q.fid)
    if names is None or name not in names or q.rel.open or len(names) != len(q.rel.columns):
        return name
    return q.rel.columns[names.index(name)]


def _of_source(q: SelectInfo, alias: str, local: dict[str, str]) -> dict[str, str]:
    """The columns of ``local`` that ``q`` passes on unchanged from the relation ``alias``."""
    out: dict[str, str] = {}
    for c, name in local.items():
        term = q.out_terms.get(name)
        if term is None:
            if q.rel.open and q.single_source:  # SELECT * of a relation whose columns are not all known
                out[c] = name
        elif term.startswith(f"{alias}."):
            out[c] = term.removeprefix(f"{alias}.")
        elif q.out_props is not None:
            # the other side of an equality (``ON a.id = b.id``), or the same column selected twice
            for t in sorted(q.out_props.closure([term]).cols):
                if t.startswith(f"{alias}.") and not t.endswith(".*") and term in q.out_props.closure([t]).cols:
                    out[c] = t.removeprefix(f"{alias}.")
                    break
    return out


def _summed_joins(a: Analysis) -> set[int]:
    """The joins (by ``id``) whose repeated rows a window aggregate adds up: ``SUM(o.amount) OVER (...)``.

    Such a sum counts a value once per copy, however right the number of rows is.
    """
    starts = [(q, columns) for q in a.queries if q.reaches_output for columns in q.window_sums]
    # a product with a value of the lines (``i.qty * o.amount``) is a value of the line: copies of the
    # order make no copy of it (the terms of a sum are looked at one by one).  As for GL05, everything
    # the value is read from has to be repeated
    return {
        id(q.multiplied[alias])
        for q, aliases in _sources(a, starts, copies=True)
        if aliases <= q.multiplied.keys()
        for alias in aliases
    }


def _padded(a: Analysis, d: Declared) -> bool:
    """Is a declared column computed from the side of an outer join that is NULL where nothing matches?"""
    starts = [
        (q, frozenset().union(*(q.out_deps.get(_local(a, q, c), frozenset()) for c in d.columns)))
        for q in a.queries
        if q.fid == a.out_fid
    ]
    try:
        return any(aliases & q.padded for q, aliases in _sources(a, starts))
    except _TooManyWays:
        return True


def _sources(
    a: Analysis, starts: Iterable[tuple[SelectInfo, frozenset[str]]], *, copies: bool = False
) -> Iterator[tuple[SelectInfo, frozenset[str]]]:
    """Follow source columns back through what they are computed from: each SELECT on the way, and the aliases read there.

    With ``copies``, not through a SELECT that has dropped the copies its joins made.
    """
    by_fid = _by_fid(a)
    todo = list(starts)
    seen = set()
    while todo:
        q, columns = todo.pop()
        if (id(q), columns) in seen:
            continue
        seen.add((id(q), columns))
        if len(seen) > 10 * _MAX_WAYS:
            raise _TooManyWays
        aliases = frozenset(c.partition(".")[0] for c in columns)
        yield q, aliases
        for alias in aliases & q.feeds.keys():
            read = {c.partition(".")[2] for c in columns if c.startswith(f"{alias}.")}
            todo += [
                (p, frozenset().union(*(p.out_deps.get(_local(a, p, c), frozenset()) for c in read)))
                for p in by_fid.get(q.feeds[alias], ())
                if p.passes or (_merges_nothing(p) and not (copies and _drops_copies(p)))
            ]


def _drops_copies(s: SelectInfo) -> bool:
    """Is the result of ``s`` one row per row of each side its joins repeat (``QUALIFY``, ``DISTINCT ON``)?"""
    joined = s.joined_props
    if joined is None or not s.multiplied:
        return False

    def once(j: JoinInfo) -> bool:
        for k in j.repeated_keys:
            of_side = joined.closure(k.cols).cols
            status = s.rel.key_status(c for c, t in s.out_terms.items() if t in of_side)
            if k.cols and status is not None and status[0] == "strict":
                return True
        return False

    return all(once(j) for j in s.multiplied.values())


def _merges_nothing(s: SelectInfo) -> bool:
    """Does the DISTINCT or GROUP BY of ``s`` leave the joined rows as they are, merging no two of them?"""
    return s.collapses and s.joined_props is not None and s.joined_props.key_status(s.out_terms.values()) is not None


# --------------------------------------------------------------------------- the two judgements


def _one_row_per(s: SelectInfo, traced: _Traced) -> bool:
    """Are the rows the joins of ``s`` produce one per declared key, and its result too?

    ``s`` may be a CTE that does not have every declared column yet (a literal that tells the
    branches of a UNION ALL apart is added later): the declared columns it has must be a key.
    A number that ``s`` gives the joined rows (``ROW_NUMBER()``) is not one of them: it is unique
    whatever the joins did, so it says nothing about them.
    """
    ways = traced.get(id(s))
    return bool(ways) and all(_one_row_per_way(s, way) for way in ways or ())


def _one_row_per_way(s: SelectInfo, way: dict[str, str]) -> bool:
    cols = [c for c in way.values() if (s.rel.open or c in s.rel.columns) and c not in s.made_up]
    if not cols or s.rel.key_status(cols) is None:
        return False
    if not s.collapses:
        return True
    # a GROUP BY or DISTINCT proves a key of its own making.  The declared key has to hold for the
    # joined rows before it: then it merges nothing, and the rows are the ones the join produced
    joined = s.joined_props
    if joined is None or not all(c in s.out_terms for c in cols):
        return False
    return joined.key_status(s.out_terms[c] for c in cols) is not None


def _broken_side(s: SelectInfo, j: JoinInfo, d: Declared, traced: _Traced) -> str | None:
    """The side of ``j`` whose rows the declared key identifies and the join repeats, if that is the case."""
    props = s.out_props
    ways = traced.get(id(s))
    if s.collapses or props is None or not ways:
        return None
    side = None
    for way in ways:
        if len(way) != len(d.columns) or not all(c in s.out_terms for c in way.values()):
            return None  # some declared column is not a column of these rows
        if s.rel.key_status(way.values()) is not None:
            return None
        side = _identified_side(props, j, frozenset(s.out_terms[c] for c in way.values()))
        if side is None:
            return None
    return side


def _identified_side(props: Props, j: JoinInfo, terms: frozenset[str]) -> str | None:
    repeated = [k for k in j.repeated_keys if k.cols]
    if not repeated or replace(props, keys=j.joined_keys, conds=()).key_status(terms) is not None:
        return None  # still a key of the joined rows: this join is not the one that breaks it
    for k in repeated:
        # the declared key is a key of that side, and nothing in it comes from the other side: two
        # copies of one row agree on all of it
        if replace(props, keys=(k,), conds=()).key_status(terms) is not None and terms <= props.closure(k.cols).cols:
            aliases = sorted({c.split(".", 1)[0] for c in k.cols if "." in c and not c.startswith("(")})
            return ", ".join(aliases) if aliases else "one side"
    return None
