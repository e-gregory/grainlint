"""Relation types (the "grain type" of a dataset) and the catalog of known relations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .props import ALL, Cond, Key, Props, _prune

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from .conventions import Conventions


def norm(name: str) -> str:
    """Normalise an identifier.  grainlint treats identifiers case-insensitively."""
    return name.strip().strip('"`[]').lower()


@dataclass(frozen=True)
class Hidden:
    """Why a relation has no key although its rows are known to be distinct things.

    The rows are (at most) one per ``cols``, but ``missing`` of those columns are not in the
    output, so no key can be stated over the columns that are.  This is an explanation for
    the reader of an ``unknown`` grain, never a fact: nothing is derived from it.
    """

    cols: tuple[str, ...]
    missing: tuple[str, ...]
    strict: bool = True
    basis: frozenset[str] = frozenset()

    def describe(self) -> str:
        return "(" + ", ".join(self.cols) + ")" + ("" if self.strict else "?")


@dataclass(frozen=True)
class RelType:
    """What is statically known about a relation.

    ``columns`` are the known output columns in order.  ``open`` means the
    relation may have further columns we do not know about (an undocumented
    source table, or ``SELECT *`` over one).
    """

    columns: tuple[str, ...] = ()
    open: bool = True
    props: Props = field(default_factory=Props)
    #: set only when there is no key: the row identity that the SELECT list left out
    hidden: Hidden | None = field(default=None, compare=False)

    # ---------------------------------------------------------------- queries
    @property
    def keys(self) -> tuple[Key, ...]:
        return self.props.keys

    @property
    def has_grain(self) -> bool:
        return bool(self.props.keys)

    @property
    def single_row(self) -> bool:
        return self.props.single_row

    def key_status(self, cols: Iterable[str]) -> tuple[str, frozenset[str]] | None:
        return self.props.key_status(frozenset(norm(c) for c in cols))

    def nullable(self, cols: Iterable[str]) -> list[str]:
        """The columns of ``cols`` that are not known to be non-NULL.

        A key with such a column is unique only among rows where it is non-NULL.  That is
        enough for a dbt ``unique`` test, but not for a ``MERGE``: ``ON t.k = s.k`` never
        matches a NULL key, so those rows are inserted again on every run.
        """
        cs = [norm(c) for c in cols]
        nn = self.props.closure(cs).nn
        return [c for c in cs if c not in nn]

    def all_columns(self) -> list[str]:
        """Known columns plus any column mentioned by a key, FD or nullability fact."""
        out = dict.fromkeys(self.columns)
        extra: set[str] = set()
        p = self.props
        for k in p.keys:
            extra |= k.cols
        for fd in p.fds:
            extra |= fd.lhs | fd.rhs
        extra |= p.notnull | set(p.consts)
        for c in p.conds:
            extra |= c.terms()
        for r in p.ranges:
            extra |= r.terms()
        for col in sorted(extra):
            if col != ALL and not col.endswith(".*"):
                out.setdefault(col)
        return list(out)

    # ------------------------------------------------------------ construction
    @classmethod
    def unknown(cls) -> RelType:
        return cls((), True, Props())

    @classmethod
    def make(
        cls,
        columns: Sequence[str] | None = None,
        keys: Iterable[Iterable[str] | Key] = (),
        *,
        lax_keys: Iterable[Iterable[str]] = (),
        not_null: Iterable[str] = (),
        open: bool | None = None,
        basis: str | None = None,
        conds: Iterable[Cond] = (),
    ) -> RelType:
        cols = tuple(norm(c) for c in (columns or ()))
        nn = frozenset(norm(c) for c in not_null)
        ks: list[Key] = []
        for k in keys:
            if isinstance(k, Key):
                ks.append(k)
            else:
                kc = frozenset(norm(c) for c in k)
                ks.append(Key(kc, True, frozenset([basis]) if basis else frozenset()))
        for k in lax_keys:
            kc = frozenset(norm(c) for c in k)
            ks.append(Key(kc, kc <= nn, frozenset([basis]) if basis else frozenset()))
        ks = [Key(k.cols, k.strict or (k.cols <= nn and ALL not in k.cols), k.basis) for k in ks]
        props = Props(tuple(_prune(ks)), (), nn, {}, tuple(conds))
        return cls(cols, (columns is None) if open is None else open, props)

    def with_keys(self, keys: Iterable[Key]) -> RelType:
        return RelType(self.columns, self.open, self.props.with_keys(keys))

    def with_notnull(self, cols: Iterable[str]) -> RelType:
        return RelType(self.columns, self.open, self.props.with_notnull(norm(c) for c in cols))

    # ------------------------------------------------------------ presentation
    def describe(self) -> str:
        return format_keys(self.props.keys)

    def to_dict(self) -> dict[str, Any]:
        return {
            "columns": list(self.columns),
            "open": self.open,
            "keys": [key_to_dict(k) for k in self.props.keys],
            "not_null": sorted(self.props.notnull),
            "grain": self.describe(),
        }

    def to_spec(self) -> dict[str, Any]:
        """The catalog spec (see :meth:`Catalog.from_dict`) that recreates this relation's keys."""
        keys = [k for k in display_order(self.props.keys) if ALL not in k.cols]
        spec: dict[str, Any] = {"columns": list(self.columns), "open": self.open}
        strict = [sorted(k.cols) for k in keys if k.strict]
        lax = [sorted(k.cols) for k in keys if not k.strict]
        if strict:
            spec["keys"] = strict
        if lax:
            spec["unique"] = lax
        nn = sorted(c for c in self.props.notnull if "." not in c and not c.startswith("("))
        if nn:
            spec["not_null"] = nn
        return spec


def key_to_dict(k: Key) -> dict[str, Any]:
    return {"columns": sorted(k.cols), "strict": k.strict, "basis": sorted(k.basis)}


def format_key(k: Key) -> str:
    if not k.cols:
        return "(single row)"
    if ALL in k.cols:
        return "(all columns)"
    s = "(" + ", ".join(sorted(k.cols)) + ")"
    return s if k.strict else s + "?"


def format_keys(keys: Sequence[Key]) -> str:
    if not keys:
        return "unknown"
    return " | ".join(format_key(k) for k in display_order(keys))


def display_order(keys: Sequence[Key]) -> list[Key]:
    """Stable presentation order: strict keys first, then shorter, then alphabetical."""
    return sorted(keys, key=lambda k: (not k.strict, len(k.cols), sorted(k.cols)))


class Catalog:
    """Known relations, looked up by (possibly qualified) name.

    A reference ``db.schema.tbl`` matches the most specific registered name
    among ``db.schema.tbl``, ``schema.tbl`` and ``tbl``.
    """

    def __init__(self) -> None:
        self._rels: dict[tuple[str, ...], RelType] = {}
        self._labels: dict[tuple[str, ...], str] = {}
        #: convention packs (:class:`grainlint.conventions.Conventions`) for tables that are not registered
        self.conventions: Conventions | None = None

    def assumed(self, name: str | Sequence[str]) -> RelType:
        """What the convention packs assume about an unregistered table (unknown without a matching rule)."""
        if not self.conventions:
            return RelType.unknown()
        parts = self._parts(name)
        return self.conventions.apply(RelType.unknown(), [".".join(parts[-2:])], source=True)

    @staticmethod
    def _parts(name: str | Sequence[str]) -> tuple[str, ...]:
        if isinstance(name, str):
            name = list(_split_name(name))
        return tuple(norm(p) for p in name if p)

    def add(self, name: str | Sequence[str], rel: RelType, label: str | None = None) -> None:
        parts = self._parts(name)
        self._rels[parts] = rel
        self._labels[parts] = label or ".".join(parts)

    def lookup(self, name: str | Sequence[str]) -> tuple[RelType, str] | None:
        parts = self._parts(name)
        for i in range(len(parts)):
            hit = self._rels.get(parts[i:])
            if hit is not None:
                return hit, self._labels[parts[i:]]
        return None

    def __contains__(self, name: str | Sequence[str]) -> bool:
        return self.lookup(name) is not None

    def names(self) -> list[str]:
        return [".".join(p) for p in self._rels]

    def to_dict(self) -> dict[str, dict[str, Any]]:
        """Serialise to the spec accepted by :meth:`from_dict` (keys and nullability; FDs are not kept)."""
        return {".".join(parts): rel.to_spec() for parts, rel in self._rels.items()}

    def copy(self) -> Catalog:
        c = Catalog()
        c._rels = dict(self._rels)
        c._labels = dict(self._labels)
        c.conventions = self.conventions
        return c

    @classmethod
    def from_dict(cls, spec: Mapping[str, Mapping[str, Any]]) -> Catalog:
        """Build from ``{"orders": {"columns": [...], "primary_key": ["id"], ...}}``.

        Per relation:

        ``columns``      known columns (omit for "unknown"; ``open: true`` if partial)
        ``primary_key``  one key, or a list of keys: unique and NOT NULL
        ``keys``         strict keys (unique, NULL counts as a value); alias of
                         ``primary_key`` without the NOT NULL guarantee
        ``unique``       lax keys: SQL ``UNIQUE`` / dbt ``unique`` test semantics
        ``not_null``     columns known to be NOT NULL
        """
        cat = cls()
        for name, s in spec.items():
            pks = s.get("primary_key", ())
            if pks and isinstance(pks[0], str):
                pks = [pks]
            nn = list(s.get("not_null", ())) + [c for k in pks for c in k]
            cat.add(
                name,
                RelType.make(
                    s.get("columns"),
                    list(s.get("keys", ())) + list(pks),
                    lax_keys=s.get("unique", ()),
                    not_null=nn,
                    open=s.get("open"),
                    basis=f"declared:{name}",
                ),
            )
        return cat


def _split_name(name: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    for ch in name:
        if quote:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in '"`':
            quote = ch
        elif ch == ".":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts
