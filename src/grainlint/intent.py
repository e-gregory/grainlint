"""Fan-out joins judged against the grain the author declared for the result.

A fan-out join is not a mistake when repeating rows is the point of the query: an order-lines
model joins orders to their lines.  What tells the two apart is the grain the result is meant
to have.  When that grain is declared (a dbt ``unique_key``, ``meta.grain``, a constraint, a
``unique`` test; ``--grain`` for plain SQL), each fan-out join is compared with it:

``matches``
    The rows the join produces are one per declared key, and they reach the result as they
    are.  The fan-out is how the query gets to its declared grain, so it is reported as
    information.  Exactly: the declared key is proven for the result; it is proven for the
    SELECT that contains the join; that SELECT does not group, aggregate or deduplicate (so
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
    from collections.abc import Iterable, Sequence

    from .analyzer import Analysis, JoinInfo, SelectInfo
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
    held = [d for d in declared if final.key_status(d.columns) is not None]
    for s in a.selects:
        if not s.reaches_output:
            continue
        for j in s.joins:
            if j.cardinality not in _FANOUT or j.severity != "warning":
                continue
            # a declared grain the join breaks comes first: when two declarations disagree (a unique
            # test on one key, meta.grain on another), matching one does not excuse breaking the other
            broken = next(((d, side) for d in declared if d not in held and (side := _broken_side(s, j, d))), None)
            if broken is not None:
                d, side = broken
                j.intent, j.declared = "breaks", d.source
                j.message += (
                    f"; this breaks the declared grain ({d.source}): {d.text} identifies one row of {side}, "
                    "and this join can repeat that row"
                )
                continue
            hit = next((d for d in held if _one_row_per(s, d)), None)
            if hit is not None:
                j.intent, j.declared, j.severity = "matches", hit.source, "info"
                j.message += f"; intended: the result is one row per {hit.text}, the declared grain ({hit.source})"
                matched += 1
    return matched


def breaks_grain(a: Analysis, d: Declared, result: RelType) -> bool:
    """Does a fan-out join of ``a`` break ``d``, as :func:`judge_fanouts` would say?  Ask before that marks the joins."""
    if a.error or result.key_status(d.columns) is not None:
        return False
    return any(
        s.reaches_output and j.cardinality in _FANOUT and j.severity == "warning" and _broken_side(s, j, d) is not None
        for s in a.selects
        for j in s.joins
    )


def _one_row_per(s: SelectInfo, d: Declared) -> bool:
    """Are the rows the joins of ``s`` produce one per declared key, and its result too?

    ``s`` may be a CTE that does not have every declared column yet (a literal that tells the
    branches of a UNION ALL apart is added later): the declared columns it has must be a key.
    """
    cols = [c for c in d.columns if s.rel.open or c in s.rel.columns]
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


def _broken_side(s: SelectInfo, j: JoinInfo, d: Declared) -> str | None:
    """The side of ``j`` whose rows the declared key identifies and the join repeats, if that is the case."""
    props = s.out_props
    if (
        s.collapses
        or props is None
        or s.rel.key_status(d.columns) is not None
        or not all(c in s.out_terms for c in d.columns)
    ):
        return None
    terms = frozenset(s.out_terms[c] for c in d.columns)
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
