"""Relational properties: keys, functional dependencies and nullability.

This module is the algebra underneath grain inference.  It knows nothing about
SQL syntax; :mod:`grainlint.analyzer` translates SQL constructs into
operations on :class:`Props`.

Vocabulary (modelled on the lax/strict distinction used by query optimizers
such as CockroachDB's ``FuncDepSet`` and Calcite's ``ignoreNulls`` flag):

*strict key*
    No two rows agree on the key columns when NULL is treated as an ordinary
    value.  ``GROUP BY``, ``DISTINCT`` and ``ROW_NUMBER() = 1`` produce strict
    keys.

*lax key*
    SQL ``UNIQUE`` semantics, which is also what dbt's ``unique`` test checks:
    no two rows agree on the key columns *among rows where every key column is
    non-NULL*.  A lax key whose columns are all known to be NOT NULL is strict.

*strict FD* ``X -> Y``
    Any two rows that agree on ``X`` (NULLs equal) agree on ``Y``.

*lax FD* ``X ~> Y``
    Only guaranteed for rows where every column of ``X`` is non-NULL.

A relation's *grain* is its set of candidate keys.  The empty key means the
relation has at most one row.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

Cols: TypeAlias = frozenset[str]

#: Marker for "every column of the relation" used by DISTINCT over a relation
#: whose column list is not fully known.
ALL = "*"

MAX_KEYS = 12

#: FD positions by determinant column, determinant columns by ``alias.*`` wildcard, FDs with an
#: empty determinant, and the size of each FD's determinant
_FDIndex: TypeAlias = tuple[dict[str, list[int]], dict[str, list[str]], list[int], list[int]]


def _wild(col: str) -> str | None:
    """``alias.*`` wildcard that covers a plain column term ``alias.col``.

    Expression terms always start with ``(`` and are never covered.
    """
    if col.startswith("("):
        return None
    head, sep, _ = col.partition(".")
    return f"{head}.*" if sep else None


@dataclass(frozen=True)
class FD:
    lhs: Cols
    rhs: Cols
    lax: bool = False
    #: on rows where ``lhs`` is entirely non-NULL the ``rhs`` columns are non-NULL
    nn_rhs: bool = False
    basis: Cols = frozenset()

    def rename(self, m: Mapping[str, str]) -> FD:
        return FD(
            frozenset(m.get(c, c) for c in self.lhs),
            frozenset(m.get(c, c) for c in self.rhs),
            self.lax,
            self.nn_rhs,
            self.basis,
        )


@dataclass(frozen=True)
class Key:
    cols: Cols
    strict: bool = True
    basis: Cols = frozenset()

    def rename(self, m: Mapping[str, str]) -> Key:
        return Key(frozenset(m.get(c, c) for c in self.cols), self.strict, self.basis)

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        inner = ", ".join(sorted(self.cols))
        return f"({inner})" if self.strict else f"({inner})?"


@dataclass(frozen=True)
class Cond:
    """A fact that becomes true once a filter ``term <op> value`` is applied.

    ``op`` is ``"="`` (value is a canonical literal) or ``"is_null"``.
    Used for ``COUNT(*) OVER (PARTITION BY p) = 1`` and for dbt snapshots
    (``dbt_valid_to IS NULL`` selects one row per ``unique_key``).

    Two further ``op`` values are never activated by a filter.  They are remarks that travel
    with the relation through projections and renames, for diagnostics about declared keys:

    ``"union"``  ``key`` holds within each of ``value`` UNION ALL branches, but not across them
    ``"null"``   ``term`` is a literal NULL (in at least one UNION ALL branch)
    """

    term: str
    op: str
    value: str | None
    key: Key | None = None
    fd: FD | None = None

    def rename(self, m: Mapping[str, str]) -> Cond:
        return Cond(
            m.get(self.term, self.term),
            self.op,
            self.value,
            self.key.rename(m) if self.key else None,
            self.fd.rename(m) if self.fd else None,
        )

    def terms(self) -> Cols:
        out = {self.term}
        if self.key:
            out |= self.key.cols
        if self.fd:
            out |= self.fd.lhs | self.fd.rhs
        return frozenset(out)


@dataclass(frozen=True)
class Range:
    """Validity ranges that do not overlap: ``hi`` is ``LEAD(lo, 1) OVER (PARTITION BY part ORDER BY lo)``.

    Among the rows that share ``part`` (NULLs grouped together, as PARTITION BY does), the
    half-open intervals ``[lo, hi)`` are pairwise disjoint: sorted by ``lo``, each one ends
    where the next one starts (rows tied on ``lo`` get the empty ``[lo, lo)``, all but the last).  ``hi`` is NULL only on the row with the greatest ``lo`` (or
    when ``lo`` is NULL, and such a row matches no range condition), so ``[lo, +inf)`` for a
    NULL ``hi`` does not overlap either.  So a row of another relation with a value ``v``
    and equal ``part`` values satisfies ``lo <= v < hi`` for at most one row.

    The fact survives filters and projections (a subset of disjoint intervals is disjoint),
    but not anything that repeats rows.
    """

    part: Cols
    lo: str
    hi: str
    basis: Cols = frozenset()

    def rename(self, m: Mapping[str, str]) -> Range:
        return Range(
            frozenset(m.get(c, c) for c in self.part), m.get(self.lo, self.lo), m.get(self.hi, self.hi), self.basis
        )

    def terms(self) -> Cols:
        return self.part | {self.lo, self.hi}


class Closure:
    """Result of an attribute-closure computation, with provenance."""

    __slots__ = ("cols", "nn", "seed", "via")

    def __init__(self, seed: Iterable[str], nn: Iterable[str]):
        self.seed = frozenset(seed)
        self.cols: set[str] = set(self.seed)
        self.nn: set[str] = set(nn)
        self.via: dict[str, FD] = {}

    def has(self, col: str) -> bool:
        if col in self.cols:
            return True
        w = _wild(col)
        return w is not None and w in self.cols

    def has_all(self, cols: Iterable[str]) -> bool:
        return all(self.has(c) for c in cols)

    def is_nn(self, col: str) -> bool:
        return col in self.nn

    def explain(self, cols: Iterable[str]) -> Cols:
        """Union of the ``basis`` labels of every FD needed to derive ``cols``."""
        out: set[str] = set()
        seen: set[str] = set()
        stack = list(cols)
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            fd = self.via.get(c)
            if fd is None:
                w = _wild(c)
                fd = self.via.get(w) if w else None
            if fd is None:
                continue
            out |= fd.basis
            stack.extend(fd.lhs)
        return frozenset(out)


@dataclass(frozen=True)
class Props:
    keys: tuple[Key, ...] = ()
    fds: tuple[FD, ...] = ()
    notnull: Cols = frozenset()
    #: column -> canonical literal text for columns holding a single value
    consts: Mapping[str, str] = field(default_factory=dict)
    conds: tuple[Cond, ...] = ()
    #: non-overlapping validity ranges (built with LEAD); constructors that combine relations drop them
    ranges: tuple[Range, ...] = ()

    # ------------------------------------------------------------------ closure
    def _index(self) -> _FDIndex:
        """FDs indexed by determinant column, for a linear-time closure."""
        idx: _FDIndex | None = self.__dict__.get("_idx")
        if idx is None:
            by_col: dict[str, list[int]] = {}
            by_wild: dict[str, list[str]] = {}
            empty: list[int] = []
            counts: list[int] = []
            for i, fd in enumerate(self.fds):
                counts.append(len(fd.lhs))
                if not fd.lhs:
                    empty.append(i)
                for c in fd.lhs:
                    lst = by_col.get(c)
                    if lst is None:
                        by_col[c] = lst = []
                        w = _wild(c)
                        if w:
                            by_wild.setdefault(w, []).append(c)
                    lst.append(i)
            idx = (by_col, by_wild, empty, counts)
            object.__setattr__(self, "_idx", idx)
        return idx

    def closure(self, seed: Iterable[str], assume_nn: Iterable[str] = ()) -> Closure:
        cl = Closure(seed, self.notnull | frozenset(assume_nn))
        fds = self.fds
        if not fds:
            return cl
        by_col, by_wild, empty, counts = self._index()
        need = list(counts)
        cols, nn, via = cl.cols, cl.nn, cl.via
        satisfied: set[str] = set()
        # FDs fire lowest index first, so the result (and which FD explains each column) does not
        # depend on set iteration order, which varies with PYTHONHASHSEED
        ready: list[int] = list(empty)
        heapq.heapify(ready)
        waiting: list[int] = []  # lax FDs whose determinant is present but not known non-NULL
        late_nn: list[int] = []  # fired FDs whose nn_rhs could not be applied yet

        def mark(tok: str) -> None:
            if tok in by_col and tok not in satisfied:
                satisfied.add(tok)
                for i in by_col[tok]:
                    need[i] -= 1
                    if need[i] == 0:
                        heapq.heappush(ready, i)
            if tok in by_wild:
                for c in by_wild[tok]:
                    if c not in satisfied:
                        satisfied.add(c)
                        for i in by_col[c]:
                            need[i] -= 1
                            if need[i] == 0:
                                heapq.heappush(ready, i)

        for tok in list(cols):
            mark(tok)
        while ready:
            i = heapq.heappop(ready)
            fd = fds[i]
            lhs_nn = fd.lhs <= nn
            if fd.lax and not lhs_nn:
                waiting.append(i)
                continue
            new = fd.rhs - cols
            if new:
                cols |= new
                for c in new:
                    via[c] = fd
                    mark(c)
            if fd.nn_rhs:
                if lhs_nn:
                    if not fd.rhs <= nn:
                        nn |= fd.rhs
                        if waiting:
                            for j in waiting:
                                heapq.heappush(ready, j)
                            waiting = []
                        if late_nn:
                            for j in late_nn:
                                heapq.heappush(ready, j)
                            late_nn = []
                else:
                    late_nn.append(i)
        return cl

    # ------------------------------------------------------------- key queries
    def _covering(self, cl: Closure) -> Key | None:
        """The smallest key that ``cl`` determines and that is non-NULL in it (a lax query assumes that in ``cl``)."""
        best: Key | None = None
        for k in self.keys:
            if ALL in k.cols or not cl.has_all(k.cols):
                continue
            if (k.strict or all(c in cl.nn for c in k.cols)) and (best is None or len(k.cols) < len(best.cols)):
                best = k
        return best

    def key_status(self, cols: Iterable[str]) -> tuple[str, Cols] | None:
        """Is ``cols`` a key?  Returns ``("strict"|"lax", basis)`` or ``None``."""
        cols = frozenset(cols)
        cl = self.closure(cols)
        k = self._covering(cl)
        if k is not None:
            return "strict", k.basis | cl.explain(k.cols)
        cl = self.closure(cols, assume_nn=cols)
        k = self._covering(cl)
        if k is not None:
            return "lax", k.basis | cl.explain(k.cols)
        return None

    def is_key(self, cols: Iterable[str]) -> bool:
        return self.key_status(cols) is not None

    def is_strict_key(self, cols: Iterable[str]) -> bool:
        st = self.key_status(cols)
        return st is not None and st[0] == "strict"

    @property
    def single_row(self) -> bool:
        return any(not k.cols and k.strict for k in self.keys)

    # -------------------------------------------------------------- minimizing
    def _relevant(self, targets: Iterable[str], pool: Sequence[str]) -> list[str]:
        """Columns of ``pool`` that can contribute to deriving ``targets``."""
        need: set[str] = set(targets)
        wilds = {w for w in (_wild(c) for c in need) if w}
        changed = True
        fds = list(self.fds)
        while changed:
            changed = False
            rest = []
            for fd in fds:
                hit = any(c in need or c in wilds for c in fd.rhs)
                if not hit:
                    # a wildcard on the rhs covers plain terms of that alias
                    hit = any(
                        c.endswith(".*") and any(n.startswith(c[:-1]) and not n.startswith("(") for n in need)
                        for c in fd.rhs
                    )
                if hit:
                    before = len(need)
                    need |= fd.lhs
                    if len(need) != before:
                        wilds = {w for w in (_wild(c) for c in need) if w}
                        changed = True
                else:
                    rest.append(fd)
            fds = rest
        return [c for c in pool if c in need]

    def minimize(self, pool: Sequence[str], base: Key, lax: bool, order: Sequence[str]) -> Cols | None:
        def ok(xs: Sequence[str]) -> bool:
            cl = self.closure(xs, assume_nn=xs if lax else ())
            if not cl.has_all(base.cols):
                return False
            return base.strict or all(c in cl.nn for c in base.cols)

        cur = list(pool)
        if not ok(cur):
            return None
        for c in order:
            if c not in cur:
                continue
            trial = [x for x in cur if x != c]
            if ok(trial):
                cur = trial
        return frozenset(cur)

    def candidate_keys(self, visible: Sequence[str], limit: int = MAX_KEYS) -> list[Key]:
        """Minimal keys expressible using only ``visible`` columns."""
        vis = list(dict.fromkeys(visible))
        found: dict[Cols, Key] = {}

        def add(cols: Cols, strict: bool, basis: Cols) -> None:
            prev = found.get(cols)
            if prev is None or (strict and not prev.strict):
                found[cols] = Key(cols, strict, basis)

        any_lax_fd = any(fd.lax for fd in self.fds)
        for base in self.keys:
            if ALL in base.cols:
                continue
            pool = self._relevant(base.cols, vis)
            for lax in (False, True):
                in_base = [c for c in pool if c in base.cols]
                out_base = [c for c in pool if c not in base.cols]
                orders = (out_base[::-1] + in_base[::-1], in_base + out_base[::-1])
                got = False
                for order in orders:
                    cols = self.minimize(pool, base, lax, order)
                    if cols is None:
                        break
                    got = True
                    cl = self.closure(cols, assume_nn=cols if lax else ())
                    strict = not lax
                    if lax and all(c in self.notnull for c in cols):
                        status = self.key_status(cols)
                        strict = status is not None and status[0] == "strict"
                    add(cols, strict, base.basis | cl.explain(base.cols))
                if got and not lax and not any_lax_fd:
                    break  # without lax dependencies the lax pass cannot find anything smaller
            if len(found) >= limit * 2:
                break

        def status_of(cols: Cols, at_least_strict: bool) -> tuple[bool, Cols] | None:
            st = self.key_status(cols)
            if st is None or (at_least_strict and st[0] != "strict"):
                return None
            return st[0] == "strict", st[1]

        # A column of a key can often be swapped for another visible column that determines
        # it (both sides of a join equality, a code next to its id): offer those keys too.
        vis_set = frozenset(vis)
        single: dict[str, list[str]] = {}
        for fd in self.fds:
            if len(fd.lhs) == 1 and not fd.lax:
                (x,) = fd.lhs
                if x in vis_set:
                    for c in fd.rhs:
                        single.setdefault(c, []).append(x)
        budget = 32
        for k in list(found.values()):
            for c in sorted(k.cols):
                for x in single.get(c, ()):
                    if x in k.cols or budget <= 0:
                        continue
                    budget -= 1
                    cand = (k.cols - {c}) | {x}
                    st = status_of(cand, k.strict)
                    if st is not None:
                        add(cand, *st)

        # Each key was minimised against the key it was derived from; make it minimal against
        # all of them, so that no reported key has a column that could be dropped.
        final: dict[Cols, Key] = {}
        for k in found.values():
            cols, strict, basis = k.cols, k.strict, k.basis
            shrinking = True
            while shrinking:
                shrinking = False
                for c in sorted(cols):
                    st = status_of(cols - {c}, strict)
                    if st is not None:
                        cols, (strict, basis) = cols - {c}, st
                        shrinking = True
                        break
            prev = final.get(cols)
            if prev is None or (strict and not prev.strict):
                final[cols] = Key(cols, strict, basis)
        keys = _prune(final.values())
        return keys[:limit]

    # ---------------------------------------------------------------- builders
    def with_keys(self, keys: Iterable[Key]) -> Props:
        return replace(self, keys=tuple(_prune(list(self.keys) + list(keys))))

    def with_fds(self, fds: Iterable[FD]) -> Props:
        new = tuple(fd for fd in fds if fd.rhs - fd.lhs)
        return replace(self, fds=self.fds + new) if new else self

    def with_notnull(self, cols: Iterable[str]) -> Props:
        nn = self.notnull | frozenset(cols)
        if nn == self.notnull:
            return self
        return replace(self, notnull=nn, keys=tuple(_upgrade(self.keys, nn)))

    def with_const(self, col: str, value: str | None, basis: Cols = frozenset()) -> Props:
        consts = dict(self.consts)
        if value is not None:
            consts[col] = value
        p = replace(self, consts=consts)
        return p.with_fds([FD(frozenset(), frozenset([col]), basis=basis)])

    def rename(self, m: Mapping[str, str]) -> Props:
        return Props(
            tuple(k.rename(m) for k in self.keys),
            tuple(fd.rename(m) for fd in self.fds),
            frozenset(m.get(c, c) for c in self.notnull),
            {m.get(c, c): v for c, v in self.consts.items()},
            tuple(c.rename(m) for c in self.conds),
            tuple(r.rename(m) for r in self.ranges),
        )

    def keys_as_fds(self, all_cols: Iterable[str]) -> list[FD]:
        rhs = frozenset(all_cols)
        out = []
        for k in self.keys:
            if ALL in k.cols:
                continue
            lax = not k.strict and not all(c in self.notnull for c in k.cols)
            out.append(FD(k.cols, rhs - k.cols, lax=lax, basis=k.basis))
        return out

    def activate(self, term: str, op: str, value: str | None) -> Props:
        """Apply the facts guarded by ``term <op> value`` (a filter was seen)."""
        if not self.conds:
            return self
        keys, fds, rest = [], [], []
        for c in self.conds:
            if c.term == term and c.op == op and (op == "is_null" or c.value == value):
                if c.key:
                    keys.append(c.key)
                if c.fd:
                    fds.append(c.fd)
            else:
                rest.append(c)
        if not keys and not fds:
            return self
        p = replace(self, conds=tuple(rest))
        return p.with_keys(keys).with_fds(fds)

    # -------------------------------------------------------------- projection
    def project(self, visible: Sequence[str], all_key: bool = False) -> Props:
        """Restrict to ``visible`` columns, re-deriving keys and FDs."""
        vis = list(dict.fromkeys(visible))
        vis_set = frozenset(vis)
        keys = self.candidate_keys(vis)
        if all_key:
            keys = _prune([*keys, Key(vis_set, True, frozenset(["DISTINCT"]))])
        fds: dict[tuple[Cols, bool], FD] = {}

        def add_fd(lhs: Cols, lax: bool) -> None:
            cl = self.closure(lhs, assume_nn=lhs if lax else ())
            rhs = frozenset(c for c in vis if cl.has(c)) - lhs
            if not rhs:
                return
            if lax:
                prev_strict = fds.get((lhs, False))
                if prev_strict is not None and rhs <= prev_strict.rhs:
                    return
            if lax:
                nn = all(c in cl.nn for c in rhs)
            else:
                # same value under another name: non-NULL on the left means non-NULL on the right
                nn = bool(lhs) and all(c in self.closure(lhs, assume_nn=lhs).nn for c in rhs)
            prev = fds.get((lhs, lax))
            if prev is None or not rhs <= prev.rhs:
                fds[(lhs, lax)] = FD(lhs, rhs, lax=lax, nn_rhs=nn, basis=cl.explain(rhs))

        # Only determinants that can fire some FD are worth a closure.
        by_col = self._index()[0] if self.fds else {}
        any_lax = any(fd.lax for fd in self.fds)
        seen_lhs: set[Cols] = set()
        add_fd(frozenset(), False)
        const_cols = frozenset(c for c in vis if c in self.closure(()).cols)
        for c in vis:
            if c in by_col and c not in const_cols:
                seen_lhs.add(frozenset([c]))
        for fd in self.fds:
            if len(fd.lhs) > 1 and fd.lhs <= vis_set:
                seen_lhs.add(fd.lhs - const_cols)
        for lhs in sorted(seen_lhs, key=sorted):  # sorted: FD order must not depend on the hash seed
            if not lhs:
                continue
            add_fd(lhs, False)
            if any_lax:
                add_fd(lhs, True)
        conds = tuple(c for c in self.conds if c.terms() <= vis_set)
        return Props(
            tuple(keys),
            tuple(fds.values()),
            self.notnull & vis_set,
            {c: v for c, v in self.consts.items() if c in vis_set},
            conds,
            tuple(r for r in self.ranges if r.terms() <= vis_set),
        )


def _upgrade(keys: Iterable[Key], notnull: Cols) -> list[Key]:
    out = []
    for k in keys:
        if not k.strict and k.cols <= notnull and ALL not in k.cols:
            out.append(Key(k.cols, True, k.basis))
        else:
            out.append(k)
    return _prune(out)


def _prune(keys: Iterable[Key]) -> list[Key]:
    """Drop duplicates and keys subsumed by a smaller key of equal or better strength."""
    uniq: dict[Cols, Key] = {}
    for k in keys:
        if not k.cols and not k.strict:
            continue  # "at most one row among rows with no NULLs" is not a usable fact
        prev = uniq.get(k.cols)
        if prev is None or (k.strict and not prev.strict):
            uniq[k.cols] = k
    ks = sorted(uniq.values(), key=lambda k: (len(k.cols), not k.strict, sorted(k.cols)))
    out: list[Key] = []
    for k in ks:
        if any(o.cols <= k.cols and (o.strict or not k.strict) for o in out):
            continue
        out.append(k)
    return out


def composite(a: Key, b: Key, strict_ok: bool = True) -> Key:
    return Key(a.cols | b.cols, a.strict and b.strict and strict_ok, a.basis | b.basis)


def iter_basis(keys: Iterable[Key]) -> Iterator[str]:
    for k in keys:
        yield from k.basis
