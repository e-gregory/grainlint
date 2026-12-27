"""Grain inference over a sqlglot AST.

Every query expression is assigned a :class:`~grainlint.relation.RelType`
(columns, candidate keys, functional dependencies, nullability).  The rules
are documented in ``docs/typing-rules.md``; each ``_Scope`` below is the
working relation of one ``SELECT`` whose columns are *terms*:

* ``alias.col``   a column of a FROM/JOIN source
* ``(<sql>)``     a canonicalised expression over such columns
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
from typing import TYPE_CHECKING, Any, Literal

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ErrorLevel

from .props import ALL, FD, Cond, Key, Props, Range, _prune, composite
from .relation import Catalog, Hidden, RelType, format_keys, norm
from .sqlparse import SqlError, line_col, parse, position

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from .conventions import Conventions
    from .props import Cols

#: What an offline dbt render writes where a value fetched from the database belongs
#: (``where loaded_at > '{{ run_query(...) }}'``), followed by a number.  It is read as a
#: constant whose value is not known: never equal to a literal, to NULL, or to another one.
DB_VALUE = "__grainlint_db_value__"

# --------------------------------------------------------------------------- options


@dataclass(frozen=True)
class Options:
    """Analysis switches.

    ``assume`` lists the practical assumptions grainlint may rely on.  Keys
    derived with their help carry an ``assume:<name>`` label in their basis.

    ``hash``      MD5/SHA/HASH of a key is a key (no collisions)
    ``cast``      casts other than to DATE/TIME/BOOLEAN keep values distinct
    ``concat``    ``a || '-' || b`` keeps (a, b) pairs distinct
    ``coalesce``  ``COALESCE(x, <literal>)`` never collides with a real value
    ``convention``  the keys and dependencies of convention packs (:mod:`grainlint.conventions`)
                    hold; without it the packs are ignored
    """

    assume: frozenset[str] = frozenset({"hash", "cast", "concat", "coalesce", "convention"})
    #: give up on a statement after this many seconds (None: no limit)
    timeout: float | None = None

    @classmethod
    def strict(cls) -> Options:
        return cls(assume=frozenset())


# --------------------------------------------------------------------------- results

#: how a finding is reported.  A Literal, so that a misspelt severity is a type error
Severity = Literal["info", "warning"]
#: how a fan-out join stands to the grain the author declared for the result (see :mod:`grainlint.intent`)
Intent = Literal["matches", "breaks"]

CARD_LABEL = {
    "one_to_one": "one-to-one",
    "many_to_one": "many-to-one",
    "one_to_many": "one-to-many (fan-out)",
    "many_to_many": "many-to-many (fan-out)",
    "cross": "cross join",
    "explode": "row-expanding (lateral/unnest)",
    "range": "range join",
    "semi": "semi/anti join",
    "anti": "anti join (unmatched rows only)",
    "unknown": "unknown cardinality",
}


@dataclass
class JoinInfo:
    """One join and what is known about it.

    ``left_unique`` / ``right_unique`` say whether that side is unique on the
    join key (``True``: proven, so no row of the *other* side can match two of
    its rows; ``False``: not unique as far as the declared keys tell;
    ``None``: nothing is known about the side).

    ``cardinality`` is read from the side whose rows the join keeps: left to
    right, except for a RIGHT JOIN, which is read right to left.  So
    ``many_to_one`` always means "the kept side's rows are not repeated".
    """

    kind: str
    cardinality: str
    left: str
    right: str
    right_name: str
    on: list[tuple[str, str]]
    left_unique: bool | None
    right_unique: bool | None
    left_grain: str
    right_grain: str
    message: str
    severity: Severity
    scope: str
    start: int | None = None
    end: int | None = None
    line: int | None = None
    col: int | None = None
    #: offset of the last identifier of the whole clause, ON condition included (``end`` is the joined relation's)
    clause_end: int | None = None
    #: catalog labels of the relations feeding each side (for lineage views)
    left_tables: list[str] = field(default_factory=list)
    right_tables: list[str] = field(default_factory=list)
    #: a fan-out whose repeated rows the same SELECT groups away without summing or counting them
    absorbed: bool = False
    #: ``matches``: the rows this fan-out produces are one per declared key, so it is intended (and
    #: reported as information); ``breaks``: it repeats rows that the declared key identifies
    intent: Intent | None = None
    #: where the grain it was judged against was declared (``unique_key in config``, ``--grain``)
    declared: str = ""
    #: the keys of the side(s) whose rows this join repeats, and of the joined rows, as scope terms
    repeated_keys: tuple[Key, ...] = field(default=(), repr=False, compare=False)
    joined_keys: tuple[Key, ...] = field(default=(), repr=False, compare=False)
    #: right-side terms that can only be NULL on an unmatched row (anti-join detection)
    _probe: frozenset[str] = field(default=frozenset(), repr=False, compare=False)

    @property
    def probe(self) -> frozenset[str]:
        return self._probe

    @property
    def fans_out(self) -> bool:
        """A join that repeats rows; not the attachment of a single-row relation, which is reported as information."""
        return self.cardinality in ("one_to_many", "many_to_many") and self.severity == "warning"

    def to_dict(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if not k.startswith("_") and not k.endswith("_keys")}
        d["on"] = [list(p) for p in self.on]
        d["label"] = CARD_LABEL.get(self.cardinality, self.cardinality)
        return d


@dataclass
class SelectInfo:
    name: str
    kind: str  # cte | final | subquery | statement
    rel: RelType
    start: int | None = None
    end: int | None = None
    line: int | None = None
    col: int | None = None
    joins: list[JoinInfo] = field(default_factory=list)
    #: a CTE's position has been moved to its alias (the first time the CTE is read)
    alias_positioned: bool = field(default=False, repr=False, compare=False)
    #: every row of this SELECT can reach the result of the query without being merged with another:
    #: it is the final SELECT, or is read (FROM / JOIN) by such a SELECT that does not group or deduplicate
    reaches_output: bool = field(default=False, repr=False, compare=False)
    #: GROUP BY, an aggregate, DISTINCT, QUALIFY or LIMIT here can merge or drop the rows the joins produce
    collapses: bool = field(default=False, repr=False, compare=False)
    fid: int = field(default=0, repr=False, compare=False)
    #: output column -> scope term, and the facts about the rows before the projection hid any column
    out_terms: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    out_props: Props | None = field(default=None, repr=False, compare=False)
    #: the facts about the joined and filtered rows, before GROUP BY, QUALIFY and DISTINCT
    joined_props: Props | None = field(default=None, repr=False, compare=False)
    #: what :mod:`grainlint.intent` needs to follow a column of the result back to this SELECT.
    #: The rows are handed on unmerged; the queries it reads (alias -> id) out of how many sources
    passes: bool = field(default=False, repr=False, compare=False)
    feeds: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    single_source: bool = field(default=False, repr=False, compare=False)
    #: output column -> the source columns it is computed from
    out_deps: dict[str, frozenset[str]] = field(default_factory=dict, repr=False, compare=False)
    #: output columns whose value is made up in this SELECT, after its joins (``ROW_NUMBER()``, ``RANDOM()``)
    made_up: frozenset[str] = field(default=frozenset(), repr=False, compare=False)
    #: the source columns of each value an additive window aggregate (``SUM(x) OVER ...``) adds up
    window_sums: list[frozenset[str]] = field(default_factory=list, repr=False, compare=False)
    #: alias -> the join that repeats its rows
    multiplied: dict[str, JoinInfo] = field(default_factory=dict, repr=False, compare=False)
    #: the aliases an outer join fills with NULLs where nothing matches
    padded: frozenset[str] = field(default=frozenset(), repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "start": self.start,
            "end": self.end,
            "line": self.line,
            "col": self.col,
            "grain": self.rel.describe(),
            "keys": self.rel.to_dict()["keys"],
            "columns": list(self.rel.columns),
            "open": self.rel.open,
            "joins": [j.to_dict() for j in self.joins],
        }


@dataclass
class Issue:
    code: str
    message: str
    start: int | None = None
    severity: Severity = "info"
    line: int | None = None
    col: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Analysis:
    sql: str
    rel: RelType
    selects: list[SelectInfo] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    #: catalog labels of every external relation referenced
    tables: list[str] = field(default_factory=list)
    unknown_tables: list[str] = field(default_factory=list)
    error: str | None = None
    #: relations created by CREATE statements in a script, in order
    created: dict[str, RelType] = field(default_factory=dict)
    #: every SELECT, the branches of set operations without a join included; the id of the final query;
    #: and the column names of each set operation, which are those of its first branch
    queries: list[SelectInfo] = field(default_factory=list, repr=False, compare=False)
    out_fid: int = field(default=0, repr=False, compare=False)
    setop_columns: dict[int, tuple[str, ...]] = field(default_factory=dict, repr=False, compare=False)

    @property
    def joins(self) -> list[JoinInfo]:
        return [j for s in self.selects for j in s.joins]

    @property
    def grain(self) -> str:
        return self.rel.describe()

    def to_dict(self) -> dict[str, Any]:
        return {
            "grain": self.grain,
            "keys": self.rel.to_dict()["keys"],
            "columns": list(self.rel.columns),
            "open": self.rel.open,
            "selects": [s.to_dict() for s in self.selects],
            "joins": [j.to_dict() for j in self.joins],
            "issues": [i.to_dict() for i in self.issues],
            "tables": list(self.tables),
            "unknown_tables": list(self.unknown_tables),
            "error": self.error,
            "created": {k: v.to_dict() for k, v in self.created.items()},
        }


# --------------------------------------------------------------------------- internals


@dataclass
class _EInfo:
    """What is known about one expression.  ``flag``: the partition terms P when the expression is
    TRUE exactly on the rows numbered 1 by ``ROW_NUMBER() OVER (PARTITION BY P ...)``."""

    term: str | None
    deps: frozenset[str] = frozenset()
    inj: str | None = None  # 'strict' | 'lax'
    strict_null: bool = False
    null_free: bool = False
    const: str | None = None
    det: bool = True
    window: bool = False
    agg: bool = False
    assumptions: frozenset[str] = frozenset()
    is_col: bool = False
    node: exp.Expr | None = None
    flag: frozenset[str] | None = None


@dataclass
class _Source:
    alias: str
    rel: RelType
    cols: dict[str, None]
    name: str
    kind: str  # table | cte | subquery | values | lateral | unnest | function | unknown
    tables: frozenset[str] = frozenset()
    #: the CTE or subquery this reads, as the id of its query (None for a table)
    fid: int | None = None
    #: for VALUES and UNNEST, the literals in each column
    literals: tuple[frozenset[str], ...] = ()

    @property
    def open(self) -> bool:
        return self.rel.open


@dataclass
class _Fact:
    kind: str  # eq | const | is_null | not_null | other
    a: _EInfo | None = None
    b: _EInfo | None = None
    value: str | None = None
    null_safe: bool = False
    deps: frozenset[str] = frozenset()
    range_terms: tuple[frozenset[str], frozenset[str]] | None = None


class _Timeout(Exception):
    pass


class _Scope:
    def __init__(self, parent: _Scope | None):
        self.parent = parent
        self.sources: dict[str, _Source] = {}
        self.props = Props()
        self.aliases: dict[str, exp.Expr] = {}
        self.merged: dict[str, str] = {}
        self.hidden: set[str] = set()  # right-hand USING columns omitted from *
        self.grouped = False
        self.subtotals = False  # GROUP BY ROLLUP / CUBE / GROUPING SETS
        self.split = False  # subtotals in which one expression may be several grouping columns
        self.counts: set[str] = set()  # aggregates over subtotals that are never NULL
        self.exploded = False  # a set-returning function in the SELECT list
        self.group_terms: frozenset[str] = frozenset()
        self.registered: set[str] = set()
        self.term_fds: dict[str, list[FD]] = {}
        self.term_deps: dict[str, frozenset[str]] = {}
        self.outer_refs: set[str] = set()
        self.expanding: set[str] = set()
        self.input_names: set[str] = set()
        self.prefer_alias = False
        self.tables: dict[str, frozenset[str]] = {}
        self.epoch = 0  # bumped whenever facts about the scope change (filters, grouping)
        self.alias_cache: dict[tuple[str, int, bool], _EInfo] = {}
        self.cycles = 0
        self.full_terms: set[str] = set()  # COALESCE(l, r) of FULL JOIN key pairs
        #: alias -> the join that repeats its rows (for the double-counting check)
        self.multiplied: dict[str, JoinInfo] = {}
        #: set by the projection: output column -> term, and the facts it projected from
        self.out_terms: dict[str, str] = {}
        self.out_props: Props | None = None

    def alias_of(self, term: str) -> str | None:
        if term.startswith(("(", "^", "?")):
            return None
        head, sep, _ = term.partition(".")
        return head if sep and head in self.sources else None

    def columns_of(self, terms: Iterable[str]) -> frozenset[str]:
        """The source columns that the given terms are computed from."""
        out: set[str] = set()
        seen: set[str] = set()
        todo = list(terms)
        while todo:
            t = todo.pop()
            if t in seen:
                continue
            seen.add(t)
            if self.alias_of(t) is not None:
                out.add(t)
            else:
                todo += self.term_deps.get(t, ())
        return frozenset(out)

    def aliases_of(self, deps: Iterable[str]) -> set[str]:
        out: set[str] = set()
        for d in deps:
            a = self.alias_of(d)
            if a is not None:
                out.add(a)
            elif d in self.term_deps:
                out |= self.aliases_of(self.term_deps[d])
        return out


#: functions that can return any of their arguments; the others are followed through their first one
_ANY_ARGUMENT = (
    exp.Coalesce,
    exp.Greatest,
    exp.Least,
    exp.Lag,
    exp.Lead,
    exp.Nvl2,
    exp.Anonymous,
    exp.UDTF,
    exp.Explode,
)

_HASH_FUNCS = {
    "MD5", "MD5_HEX", "MD5_BINARY", "MD5_NUMBER_LOWER64", "MD5_NUMBER_UPPER64", "SHA", "SHA1", "SHA1_HEX",
    "SHA2", "SHA2_HEX", "SHA256", "SHA512", "HASH", "FARM_FINGERPRINT", "XXHASH64", "TO_HEX", "HEX",
    "HEX_ENCODE", "BASE64_ENCODE", "TO_BASE64", "SHA224", "SHA384", "MD5DIGEST",
    # how sqlglot names Trino's md5(), sha1(), ... (binary digests) and lower(to_hex(...))
    "MD5_DIGEST", "S_H_A1_DIGEST", "S_H_A2_DIGEST", "SHA1_DIGEST", "SHA2_DIGEST", "LOWER_HEX",
}  # fmt: skip
_NONDET_FUNCS = {
    "RAND", "RANDOM", "UUID", "UUID_STRING", "GEN_RANDOM_UUID", "NEWID", "GENERATE_UUID", "RANDSTR",
    "UNIFORM", "NORMAL", "SEQ1", "SEQ2", "SEQ4", "SEQ8", "NEXTVAL", "RANDN", "UUID4", "UUID7",
    # not functions of the grouping columns' values: they tell subtotal rows apart
    "GROUPING", "GROUPING_ID",
}  # fmt: skip
_SET_RETURNING = (
    exp.Unnest,
    exp.Explode,
    exp.Posexplode,
    exp.GenerateSeries,
    exp.ExplodingGenerateSeries,
    exp.Anonymous,
)
#: functions that return several rows when written in a SELECT list (PostgreSQL, Spark, DuckDB's UNNEST)
_SRF_TYPES = tuple(
    t for t in (getattr(exp, n, None) for n in ("Unnest", "Explode", "Posexplode", "ExplodingGenerateSeries", "Inline"))
    if t is not None
)  # fmt: skip
_SRF_NAMES = {
    "UNNEST", "EXPLODE", "EXPLODE_OUTER", "POSEXPLODE", "POSEXPLODE_OUTER", "INLINE", "INLINE_OUTER", "STACK",
    "JSON_ARRAY_ELEMENTS", "JSON_ARRAY_ELEMENTS_TEXT", "JSONB_ARRAY_ELEMENTS", "JSONB_ARRAY_ELEMENTS_TEXT",
    "JSON_EACH", "JSON_EACH_TEXT", "JSONB_EACH", "JSONB_EACH_TEXT", "JSON_OBJECT_KEYS", "JSONB_OBJECT_KEYS",
    "REGEXP_SPLIT_TO_TABLE", "STRING_TO_TABLE", "GENERATE_SUBSCRIPTS", "REGEXP_MATCHES", "JSONB_PATH_QUERY",
}  # fmt: skip
_LOSSY_TYPES = {"DATE", "TIME", "BOOLEAN", "TIMETZ", "DATE32"}
_RANKS = (exp.Rank, exp.DenseRank)
_NESTED = (exp.Select, exp.SetOperation, exp.Subquery)
#: aggregates whose value over a whole partition does not depend on the order the rows are read in
_WHOLE_PARTITION_AGGS = (exp.Sum, exp.Count, exp.Min, exp.Max, exp.Avg, exp.CountIf)


def _arg(node: exp.Expr, name: str) -> Any:
    v = node.args.get(name)
    if v is None:
        v = node.args.get(name + "_")
    return v


def _is_star(e: exp.Expr) -> bool:
    """``*`` or ``t.*`` in a select list."""
    e = _unwrap(e)
    return isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))


def _unwrap(e: exp.Expr) -> exp.Expr:
    while isinstance(e, (exp.Paren, exp.Alias)):
        e = e.this
    return e


def _conjuncts(e: exp.Expr | None) -> list[exp.Expr]:
    if e is None:
        return []
    e = e.unnest() if isinstance(e, exp.Paren) else e
    if isinstance(e, exp.And):
        return _conjuncts(e.this) + _conjuncts(e.expression)
    return [e]


def _null_safe_or(e: exp.Or) -> tuple[exp.Expr, exp.Expr] | None:
    """``(a, b)`` when ``e`` is ``a = b OR (a IS NULL AND b IS NULL)``, in either order."""
    left, right = _unwrap(e.this), _unwrap(e.expression)
    for eq, nulls in ((left, right), (right, left)):
        if not isinstance(eq, exp.EQ) or not isinstance(nulls, exp.And):
            continue
        tested = []
        for part in (_unwrap(nulls.this), _unwrap(nulls.expression)):
            test = _null_test(part)
            if test is not None and not test[1]:
                tested.append(test[0].sql())
        if sorted(tested) == sorted([eq.this.sql(), eq.expression.sql()]) and tested[0] != tested[1]:
            return eq.this, eq.expression
    return None


def _at_most_one(c: exp.Expr) -> exp.Expr | None:
    """``x`` when ``c`` is ``x <= 1``, ``x < 2``, ``1 >= x`` or ``2 > x``."""
    if not isinstance(c, (exp.LT, exp.LTE, exp.GT, exp.GTE)):
        return None
    a: exp.Expr = c.this
    b: exp.Expr = c.expression
    la, lb = _literal(a), _literal(b)
    var: exp.Expr
    op: type[exp.Binary]
    if lb is not None and la is None:
        var, lit, op = a, lb, type(c)
    elif la is not None and lb is None:
        flip = {exp.LT: exp.GT, exp.GT: exp.LT, exp.LTE: exp.GTE, exp.GTE: exp.LTE}
        var, lit, op = b, la, flip[type(c)]
    else:
        return None
    if (op is exp.LTE and lit == "1") or (op is exp.LT and lit == "2"):
        return var
    return None


def _null_test(e: exp.Expr) -> tuple[exp.Expr, bool] | None:
    """``(x, negated)`` when ``e`` is ``x IS NULL`` (False) or ``x IS NOT NULL`` (True).

    sqlglot spells ``IS NOT NULL`` as ``NOT (x IS NULL)`` in most dialects, and as
    ``Is(x, NULL, negate=True)`` in PostgreSQL.
    """
    negated = False
    e = _unwrap(e)
    while isinstance(e, exp.Not):
        negated = not negated
        e = _unwrap(e.this)
    if not isinstance(e, exp.Is) or _literal(e.expression) != "NULL":
        return None
    if e.args.get("negate"):
        negated = not negated
    return e.this, negated


def _literal(e: exp.Expr) -> str | None:
    """Canonical text of a literal-ish constant expression, else ``None``."""
    e = _unwrap(e)
    if isinstance(e, exp.Literal):
        return None if DB_VALUE in str(e.this) else e.sql()
    if isinstance(e, exp.Boolean):
        return "TRUE" if e.this else "FALSE"
    if isinstance(e, exp.Null):
        return "NULL"
    if isinstance(e, exp.Neg) and isinstance(e.this, exp.Literal):
        return "-" + e.this.sql()
    if isinstance(e, exp.HexString):
        # 0xAB, X'ab': hex digits are case-insensitive
        return f"x'{str(e.this).lower()}'"
    if isinstance(e, exp.RawString):
        return exp.Literal.string(str(e.this)).sql()
    if isinstance(e, (exp.ByteString, exp.BitString)):
        return f"{'b' if isinstance(e, exp.ByteString) else 'bit'}'{e.this}'"
    if isinstance(e, (exp.Cast,)) and (inner := _literal(e.this)) is not None:
        return _cast_literal(e, inner)
    return None


_LITERAL_NODES = (exp.Literal, exp.Boolean, exp.Null, exp.Neg, exp.HexString, exp.RawString, exp.ByteString,
                  exp.BitString)  # fmt: skip
#: casts to these types return the string they are given
_TEXT_TYPES = {"VARCHAR", "TEXT", "NVARCHAR", "STRING"}
_INT_TYPES = {"TINYINT", "SMALLINT", "INT", "INTEGER", "BIGINT", "HUGEINT", "INT64", "INT128", "INT256", "UTINYINT",
              "USMALLINT", "UINT", "UBIGINT", "UINT64", "UINT128", "UINT256"}  # fmt: skip
_ISO_DATE = re.compile(r"'\d{4}-\d{2}-\d{2}'")
_ISO_TIMESTAMP = re.compile(r"'\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?'")
_TYPED = re.compile(r"CAST\((.*) AS ([A-Z0-9_]+)\)", re.DOTALL)


def _cast_literal(e: exp.Cast, inner: str) -> str:
    """Canonical text of ``CAST(<literal> AS <type>)``.

    A cast to an unbounded string type is the literal itself, and a cast of NULL is NULL.
    Any other cast keeps its type in the text: ``CAST('1' AS INT)`` and ``CAST('01' AS INT)``
    are the same value under different spellings, which :func:`_const_key` has to know.
    """
    to = e.args.get("to")
    tname = (to.this.name if isinstance(to, exp.DataType) and hasattr(to.this, "name") else str(to)).upper()
    if type(e) is not exp.Cast or e.args.get("safe"):
        return f"TRY_CAST({inner} AS {tname})"  # may be NULL: never provably equal to or different from anything
    if inner == "NULL":
        return inner
    if tname in _TEXT_TYPES and isinstance(to, exp.DataType) and not to.expressions and inner.startswith("'"):
        return inner
    return f"CAST({inner} AS {tname})"


def _const_key(text: str | None) -> tuple[str, Any] | None:
    """A comparable value for the canonical text of a constant (see :func:`_literal`).

    Two constants are *provably different* values when both have a key of the same kind and
    the keys differ (``NULL`` differs from every non-NULL constant: a strict key counts NULL as
    a value).  Text that differs is not enough: ``1`` and ``1.0``, ``0xAB`` and ``0xab``,
    ``DATE '2020-1-1'`` and ``DATE '2020-01-01'`` are equal values.  Strings are compared
    case-sensitively and without trailing blanks (which Redshift and ``CHAR`` ignore).
    """
    if text is None:
        return None
    if text == "NULL":
        return ("null", None)
    if text in ("TRUE", "FALSE"):
        return ("bool", text)
    if text.startswith("x'"):
        return ("hex", text[2:-1].lstrip("0"))
    if text.startswith("b'"):
        return ("bytes", text)
    if text.startswith("'"):
        return ("str", text[1:-1].rstrip(" "))
    typed = _TYPED.fullmatch(text)
    if typed is not None:
        inner, tname = typed.group(1), typed.group(2)
        if tname in _INT_TYPES:
            digits = inner[1:-1] if inner.startswith("'") else inner
            return ("num", int(digits)) if re.fullmatch(r"-?\d+", digits) else None
        if tname == "DATE" and _ISO_DATE.fullmatch(inner):
            return ("date", inner)
        if tname in ("TIMESTAMP", "DATETIME", "TIMESTAMPNTZ") and _ISO_TIMESTAMP.fullmatch(inner):
            return ("timestamp", inner[1:-1] + (" 00:00:00" if len(inner) == 12 else ""))
        return None
    try:
        return ("num", int(text)) if re.fullmatch(r"-?\d+", text) else ("num", float(text))
    except ValueError:
        return None


def _all_differ(texts: Iterable[str | None]) -> bool:
    """Are the constants pairwise provably different?  (See :func:`_const_key`.)"""
    keys = [_const_key(t) for t in texts]
    if any(k is None for k in keys):
        return False
    kinds = {k[0] for k in keys if k is not None and k[0] != "null"}
    return len(kinds) <= 1 and len(set(keys)) == len(keys)


def _bare_literal(e: exp.Expr) -> str | None:
    """A literal's value without its type (``'-1'``, ``-1.0`` and ``CAST(-1 AS BIGINT)`` alike).

    ``None`` for anything else, and for NULL.
    """
    e = _unwrap(e)
    while isinstance(e, exp.Cast):
        e = _unwrap(e.this)
    text = _literal(e)
    if text is None or text == "NULL":
        return None
    text = text.strip("'")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return text
    return format(number.normalize() + 0, "f") if number.is_finite() and abs(number.adjusted()) < 40 else text


def _literals(e: exp.Expr) -> frozenset[str]:
    return frozenset(x for x in map(_bare_literal, e.walk()) if x is not None)


def _values_literals(node: exp.Values, width: int) -> list[frozenset[str]]:
    """Per column, the literals of a VALUES list."""
    rows = [e.expressions if isinstance(e, exp.Tuple) else [e] for e in node.expressions]
    if any(len(row) != width for row in rows):
        return [_literals(node)] * width
    return [frozenset().union(*(_literals(row[i]) for row in rows)) for i in range(width)]


def _func_name(e: exp.Expr) -> str:
    if isinstance(e, exp.Anonymous):
        return str(e.this).upper()
    return (e.sql_name() if hasattr(e, "sql_name") else type(e).__name__).upper()


# --------------------------------------------------------------------------- analyzer


class Analyzer:
    """Infers grain for SQL queries against a :class:`Catalog` of known relations."""

    def __init__(self, catalog: Catalog | None = None, dialect: str | None = None, options: Options | None = None):
        self.catalog = catalog or Catalog()
        self.dialect = dialect
        self.options = options or Options()
        self._reset("")

    # ----------------------------------------------------------------- public
    def analyze(self, sql: str, name: str = "query") -> Analysis:
        """Analyse a SQL string (one query, or a script of several statements)."""
        self._reset(sql)
        try:
            trees = parse(sql, self.dialect)
        except SqlError as e:
            a = Analysis(sql, RelType.unknown(), error=str(e))
            a.issues.append(Issue("parse-error", str(e), line=e.line, col=e.col))
            return a
        rel = RelType.unknown()
        created: dict[str, RelType] = {}
        try:
            for tree in trees:
                r = self._statement(tree, name, created)
                if r is not None:
                    rel = r
        except RecursionError:
            self._an.error = "query is nested too deeply to analyse"
        except _Timeout:
            self._an.error = f"analysis exceeded the {self.options.timeout:g}s time limit"
        a = self._an
        a.rel = rel
        a.created = created
        a.out_fid = self._out_fid
        a.tables = sorted(self._tables)
        a.unknown_tables = sorted(self._unknown)
        for s in a.selects:
            self._locate(s)
            for j in s.joins:
                self._locate(j)
        for i in a.issues:
            self._locate(i)
        a.selects.sort(key=lambda s: (s.start is None, s.start or 0))
        reach = {self._out_fid}
        grew = True
        while grew:
            more = {read for reader, read in self._flow if reader in reach} - reach
            grew = bool(more)
            reach |= more
        for s in a.selects + a.queries:
            s.reaches_output = s.fid in reach
        return a

    # --------------------------------------------------------------- plumbing
    def _reset(self, sql: str) -> None:
        self._sql = sql
        self._an = Analysis(sql, RelType.unknown())
        self._ctes: list[dict[str, RelType]] = []
        self._cte_tables: list[dict[str, frozenset[str]]] = []
        # Which queries hand their rows on unmerged.  Every query (the final one, a CTE, a subquery
        # in FROM; the branches of a set operation share its id) has an id; ``_flow`` holds
        # (reader, read) for each SELECT that reads a CTE or subquery and neither groups nor deduplicates
        self._cte_fids: list[dict[str, int]] = []
        self._fids = 0
        self._fid_stack: list[int] = [0]
        #: query id -> per output column, the literals that the query itself writes into it
        self._written: dict[int, tuple[frozenset[str], ...]] = {}
        self._last_fid = 0
        self._out_fid = 0
        self._flow: list[tuple[int, int]] = []
        self._tables: set[str] = set()
        self._unknown: set[str] = set()
        self._local = self.catalog.copy()
        self._anon = 0
        self._ticks = 0
        self._deadline = None if self.options.timeout is None else time.monotonic() + self.options.timeout

    def _locate(self, obj: SelectInfo | JoinInfo | Issue) -> None:
        if obj.start is not None:
            obj.line, obj.col = line_col(self._sql, obj.start)

    def _issue(self, code: str, message: str, node: exp.Expr | None = None, severity: Severity = "info") -> None:
        pos = position(node)
        if any(i.code == code and i.message == message for i in self._an.issues):
            return
        self._an.issues.append(Issue(code, message, pos[0] if pos else None, severity))

    def _assume(self, name: str) -> bool:
        return name in self.options.assume

    # -------------------------------------------------------------- statements
    def _statement(self, tree: exp.Expr, name: str, created: dict[str, RelType]) -> RelType | None:
        if isinstance(tree, exp.Create):
            target = tree.this
            schema = target if isinstance(target, exp.Schema) else None
            table = schema.this if schema is not None else target
            if not isinstance(table, exp.Table):
                return None
            tname = ".".join(p.name for p in table.parts)
            query = tree.expression
            if isinstance(query, exp.Query):
                rel = self._query(query, None, norm(table.name), "statement")
                if schema is not None and schema.expressions and not rel.open:
                    names = [norm(c.name) for c in schema.expressions if isinstance(c, (exp.Identifier, exp.ColumnDef))]
                    if len(names) == len(rel.columns):
                        rel = _rename_cols(rel, names)
            elif schema is not None:
                rel = _ddl_rel(schema, tname)
            else:
                return None
            self._local.add(tname, rel, label=norm(table.name))
            created[norm(table.name)] = rel
            return rel
        if isinstance(tree, exp.Insert) and isinstance(tree.expression, exp.Query):
            return self._output(self._query(tree.expression, None, name, "final"))
        if isinstance(tree, exp.Query):
            return self._output(self._query(tree, None, name, "final"))
        return None

    def _output(self, rel: RelType) -> RelType:
        """Note that the query just analysed is the one whose rows are the result."""
        self._out_fid = self._last_fid
        return rel

    # ------------------------------------------------------------------ query
    def _query(self, node: exp.Expr, parent: _Scope | None, name: str, kind: str) -> RelType:
        if kind == "branch":  # a branch of a set operation is part of that query
            return self._query_node(node, parent, name, kind)
        self._fids += 1
        fid = self._fids
        self._fid_stack.append(fid)
        try:
            return self._query_node(node, parent, name, kind)
        finally:
            self._fid_stack.pop()
            self._last_fid = fid

    def _query_node(self, node: exp.Expr, parent: _Scope | None, name: str, kind: str) -> RelType:
        if isinstance(node, exp.Subquery):
            ctes = _arg(node, "with")
            if ctes is None and not node.args.get("pivots"):
                return self._query_node(node.this, parent, name, kind)
            self._push_ctes(ctes, parent)
            try:
                rel = self._query_node(node.this, parent, name, kind)
            finally:
                self._pop_ctes()
            if node.args.get("pivots"):
                rel = RelType.unknown()
            return rel
        if isinstance(node, exp.Select):
            return self._select(node, parent, name, kind)
        if isinstance(node, exp.SetOperation):
            return self._setop(node, parent, name, kind)
        if isinstance(node, exp.Values):
            rel = _values_rel(node)
            self._record_written(_values_literals(node, len(rel.columns)))
            return rel
        if isinstance(node, exp.Table):
            scope = _Scope(parent)
            return self._source(node, scope).rel
        self._issue("unsupported", f"unsupported query form {type(node).__name__}", node)
        return RelType.unknown()

    def _push_ctes(self, with_: exp.Expr | None, parent: _Scope | None) -> None:
        frame: dict[str, RelType] = {}
        tframe: dict[str, frozenset[str]] = {}
        fids: dict[str, int] = {}
        self._ctes.append(frame)
        self._cte_tables.append(tframe)
        self._cte_fids.append(fids)
        if with_ is None:
            return
        recursive = bool(with_.args.get("recursive"))
        for cte in with_.expressions:
            cname = norm(cte.alias)
            if recursive and _references(cte.this, cname):
                frame[cname] = RelType.unknown()
                rel = self._query(cte.this, parent, cname, "cte")
                rel = RelType(rel.columns, rel.open, Props())
                # a step may move a value from one column to another
                written = self._written.get(self._last_fid, ())
                self._written[self._last_fid] = (frozenset().union(*written),) * len(written)
                self._issue("recursive-cte", f"recursive CTE {cname}: grain not inferred", cte)
                for s in self._an.selects:
                    if s.name == cname and s.kind == "cte":
                        s.rel = rel
            else:
                rel = self._query(cte.this, parent, cname, "cte")
            alias = cte.args.get("alias")
            names = [norm(c.name) for c in (alias.columns if alias is not None else [])]
            if names and not rel.open and len(names) == len(rel.columns):
                self._rename_lineage(self._last_fid, rel.columns, names)
                rel = _rename_cols(rel, names)
            frame[cname] = rel
            fids[cname] = self._last_fid
            # what the CTE reads (directly or through other CTEs)
            tframe[cname] = self._query_tables(cte.this)
            pos = position(alias.this) if alias is not None else None
            for s in self._an.selects:
                if s.kind == "cte" and s.name == cname and pos and not s.alias_positioned:
                    s.start, s.end = pos
                    s.alias_positioned = True
                    s.rel = rel

    def _rename_lineage(self, fid: int, old: Sequence[str], new: Sequence[str]) -> None:
        """``WITH t(a, b) AS (...)`` renames what the query ``fid`` calls its columns."""
        if fid in self._an.setop_columns:
            self._an.setop_columns[fid] = tuple(new)
            return
        names = list(zip(old, new, strict=True))
        for q in self._an.queries:
            if q.fid == fid:
                q.out_terms = {n: q.out_terms[o] for o, n in names if o in q.out_terms}
                q.out_deps = {n: q.out_deps[o] for o, n in names if o in q.out_deps}
                q.made_up = frozenset(n for o, n in names if o in q.made_up)

    def _pop_ctes(self) -> None:
        self._ctes.pop()
        self._cte_tables.pop()
        self._cte_fids.pop()

    def _query_tables(self, node: exp.Expr) -> frozenset[str]:
        out: set[str] = set()
        for t in node.find_all(exp.Table):
            if not isinstance(t.this, exp.Identifier):
                continue
            nm = norm(t.name)
            if not t.args.get("db"):
                hit = self._cte_tables_lookup(nm)
                if hit is not None:
                    out |= hit
                    continue
                if self._cte_lookup(nm) is not None:
                    continue
            found = self._local.lookup([p.name for p in t.parts])
            out.add(found[1] if found else ".".join(norm(p.name) for p in t.parts))
        return frozenset(out)

    def _cte_lookup(self, name: str) -> RelType | None:
        for frame in reversed(self._ctes):
            if name in frame:
                return frame[name]
        return None

    def _cte_fid(self, name: str) -> int | None:
        for frame in reversed(self._cte_fids):
            if name in frame:
                return frame[name]
        return None

    def _cte_tables_lookup(self, name: str) -> frozenset[str] | None:
        for frame in reversed(self._cte_tables):
            if name in frame:
                return frame[name]
        return None

    # ----------------------------------------------------------------- set ops
    def _setop(self, node: exp.SetOperation, parent: _Scope | None, name: str, kind: str) -> RelType:
        self._push_ctes(_arg(node, "with"), parent)
        fid, mark, first = self._fid_stack[-1], len(self._flow), len(self._an.queries)
        merges = True  # UNION (DISTINCT), EXCEPT, INTERSECT and LIMIT merge or drop the rows of the branches
        try:
            if isinstance(node, exp.Union):
                branches: list[exp.Expr] = []
                all_flags: list[bool] = []
                self._flatten_union(node, branches, all_flags)
                rels = [self._query(b, parent, name, "branch") for b in branches]
                rel = _union_rel(rels, distinct=not all(all_flags))
                merges = not all(all_flags) or node.args.get("limit") is not None
            else:
                left = self._query(node.this, parent, name, "branch")
                right = self._query(node.expression, parent, name, "branch")
                rel = _except_intersect_rel(
                    left, right, isinstance(node, exp.Intersect), node.args.get("distinct") is not False
                )
            limit = node.args.get("limit")
            if limit is not None and _limit_one(limit):
                rel = RelType(
                    rel.columns, rel.open, rel.props.with_keys([Key(frozenset(), True, frozenset(["LIMIT 1"]))])
                )
        finally:
            self._pop_ctes()
        if merges:
            self._flow[mark:] = [e for e in self._flow[mark:] if e[0] != fid]
            for q in self._an.queries[first:]:
                q.passes = q.passes and q.fid != fid
        if rel.open or node.args.get("by_name"):
            self._an.setop_columns.pop(fid, None)
            # the branches do not line up by position: any literal may be in any column
            self._written[fid] = (frozenset().union(*self._written.get(fid, ())),) * len(rel.columns)
        else:
            self._an.setop_columns[fid] = rel.columns
        if kind != "branch":
            pos = position(node)
            info = SelectInfo(name, kind, rel, pos[0] if pos else None, pos[1] if pos else None)
            info.fid, info.collapses = fid, merges
            self._an.selects.append(info)
        return rel

    def _flatten_union(self, node: exp.Expr, branches: list[exp.Expr], all_flags: list[bool]) -> None:
        if (isinstance(node, exp.Union) and _arg(node, "with") is None) or (
            isinstance(node, exp.Union) and not branches and not all_flags
        ):
            distinct = node.args.get("distinct")
            for side in (node.this, node.expression):
                inner = side
                if (
                    isinstance(inner, exp.Union)
                    and _arg(inner, "with") is None
                    and not inner.args.get("limit")
                    and (inner.args.get("distinct") is False) == (distinct is False)
                    and not inner.args.get("by_name")
                ):
                    self._flatten_union(inner, branches, all_flags)
                else:
                    branches.append(side)
            all_flags.append(distinct is False)
        else:
            branches.append(node)

    # ------------------------------------------------------------------ select
    def _select(self, sel: exp.Select, parent: _Scope | None, name: str, kind: str) -> RelType:
        self._push_ctes(_arg(sel, "with"), parent)
        try:
            pos = position(sel) if "start" in sel.meta else None
            sinfo = SelectInfo(name, kind, RelType.unknown(), pos[0] if pos else None, pos[1] if pos else None)
            sinfo.fid = self._fid_stack[-1]
            scope = _Scope(parent)
            self._prescan(sel, scope)
            from_ = _arg(sel, "from")
            joins = list(sel.args.get("joins") or [])
            if from_ is not None:
                # ``FROM (a JOIN b ON ...) JOIN c`` and DuckDB's FROM-first form keep joins on the FROM item
                head, nested = _flatten_from(from_.this)
                src = self._source(head, scope)
                self._add_source(scope, src)
                scope.props = _prefixed(src)
                joins = nested + joins
            elif not any(n for e in sel.expressions for n in e.find_all(*_SET_RETURNING)):
                # no FROM clause: exactly one row
                scope.props = Props((Key(frozenset(), True, frozenset(["no FROM"])),))
            self._joins(scope, joins, sel, sinfo)
            for lat in sel.args.get("laterals") or []:
                self._lateral_view(scope, lat, sinfo)
            where = sel.args.get("where")
            if where is not None:
                self._anti_joins(scope, sinfo, self._filter(scope, where.this))
            for e in sel.expressions:
                if isinstance(e, exp.Alias):
                    scope.aliases.setdefault(norm(e.alias), e.this)
            if sel.args.get("connect") or sel.args.get("match"):
                scope.props = Props()
            sinfo.joined_props = scope.props
            grouped_distinct = self._group(scope, sel, sinfo)
            having = sel.args.get("having")
            if having is not None:
                scope.prefer_alias = True
                self._filter(scope, having.this)
                scope.prefer_alias = False
            qualify = sel.args.get("qualify")
            if qualify is not None:
                scope.prefer_alias = True
                self._filter(scope, qualify.this)
                scope.prefer_alias = False
            distinct = sel.args.get("distinct")
            if distinct is not None and distinct.args.get("on") is not None:
                on = distinct.args["on"]
                exprs = on.expressions if isinstance(on, exp.Tuple) else [on]
                terms = [self._term(scope, x) for x in exprs]
                scope.props = scope.props.with_keys([Key(frozenset(terms), True, frozenset(["DISTINCT ON"]))])
                distinct = None
            rel = self._project(scope, sel, distinct is not None or grouped_distinct)
            limit = sel.args.get("limit")
            sinfo.out_terms, sinfo.out_props = scope.out_terms, scope.out_props
            sinfo.collapses = bool(
                scope.grouped or grouped_distinct or sel.args.get("group") is not None or having is not None
                or qualify is not None or sel.args.get("distinct") is not None or limit is not None
                or sel.args.get("connect") or sel.args.get("match")
            )  # fmt: skip
            self._lineage(scope, sel, sinfo)
            self._record_written(self._written_columns(scope, sel, rel))
            if not sinfo.collapses:
                self._flow += [(sinfo.fid, s.fid) for s in scope.sources.values() if s.fid is not None]
            if limit is not None and _limit_one(limit):
                rel = RelType(
                    rel.columns, rel.open, rel.props.with_keys([Key(frozenset(), True, frozenset(["LIMIT 1"]))])
                )
        finally:
            self._pop_ctes()
        sinfo.rel = rel
        self._an.queries.append(sinfo)
        if kind != "branch" or sinfo.joins:
            self._an.selects.append(sinfo)
        return rel

    def _record_written(self, cols: Sequence[frozenset[str]]) -> None:
        """Add to the current query's columns; the branches of a set operation line up by position."""
        fid = self._fid_stack[-1]
        old = self._written.get(fid, ())
        nothing: frozenset[str] = frozenset()
        self._written[fid] = tuple(a | b for a, b in zip_longest(old, cols, fillvalue=nothing))

    def _written_columns(self, scope: _Scope, sel: exp.Select, rel: RelType) -> list[frozenset[str]]:
        items: dict[str, exp.Expr] = {}
        for i, e in enumerate(sel.expressions):
            if isinstance(e, exp.Alias) or e.output_name:
                items.setdefault(norm(e.alias if isinstance(e, exp.Alias) else e.output_name), e)
            else:
                items.setdefault(f"_col_{i}", e)
        replaced = [x for e in sel.expressions for star in e.find_all(exp.Star) for x in star.args.get("replace") or ()]
        items.update({norm(x.alias): x for x in replaced if x.alias})
        out = []
        for c in rel.columns:
            e = items.get(c)
            out.append(
                self._literals_in(scope, e) if e is not None else self._literals_of(scope, scope.out_terms.get(c))
            )
        return out

    def _literals_of(self, scope: _Scope, term: str | None) -> frozenset[str]:
        """The literals that the subqueries and CTEs of this query write into the columns ``term`` reads."""
        out: frozenset[str] = frozenset()
        for t in scope.columns_of([term] if term else []):
            alias, _, name = t.partition(".")
            src = scope.sources.get(alias)
            if src is None:
                continue
            cols = src.literals if src.fid is None else self._written.get(src.fid, ())
            if name in src.rel.columns and len(cols) == len(src.rel.columns):
                out |= cols[src.rel.columns.index(name)]
            else:
                out = out.union(*cols)
        return out

    def _literals_in(self, scope: _Scope, e: exp.Expr) -> frozenset[str]:
        """The literals that the query itself makes a possible value of ``e``."""
        out: set[str] = set()
        expanded: set[str] = set()  # SELECT aliases: once each, however often they are referred to
        todo: list[exp.Expr | None] = [e]
        while todo:
            item = todo.pop()
            if item is None or isinstance(item, exp.DataType):
                continue
            e = _unwrap(item)
            lit = _bare_literal(e)
            if lit is not None:
                out.add(lit)
            elif isinstance(e, exp.Column):
                name = norm(e.name)
                alias = scope.aliases.get(name) if not e.table and name not in expanded else None
                if alias is not None and not any(name in s.cols for s in scope.sources.values()):
                    expanded.add(name)
                    todo.append(alias)
                elif name not in expanded or e.table:
                    out |= self._literals_of(scope, self._column(scope, e).term)
            elif isinstance(e, exp.Case):
                todo += [*(i.args.get("true") for i in e.args.get("ifs") or ()), e.args.get("default")]
            elif isinstance(e, exp.If):
                todo += [e.args.get("true"), e.args.get("false")]
            elif isinstance(e, exp.Query):
                out |= _literals(e)
            elif isinstance(e, (exp.Binary, exp.Concat, exp.ConcatWs, exp.Predicate)) or (
                isinstance(e, exp.Func) and _func_name(e) in _HASH_FUNCS
            ):
                pass  # a new value: only by accident one of the literals it is made of
            elif isinstance(e, _ANY_ARGUMENT) or not isinstance(e, (exp.Func, exp.Window, exp.Filter, exp.WithinGroup)):
                todo += e.iter_expressions()
            elif isinstance(e.this, exp.Expression):
                todo.append(e.this)  # not what it is partitioned or filtered by, nor a number of digits
        return frozenset(out)

    def _collides(self, scope: _Scope, x: exp.Expr, sentinel: exp.Expr) -> bool:
        """Whether the query itself may have written ``sentinel`` into ``x``."""
        written = self._literals_in(scope, x)
        if not written:
            return False
        values = self._literals_in(scope, sentinel)
        return not values or bool(values & written)

    def _lineage(self, scope: _Scope, sel: exp.Select, sinfo: SelectInfo) -> None:
        """Record where the output columns come from, for :mod:`grainlint.intent`."""
        sinfo.passes = not sinfo.collapses
        sinfo.feeds = {alias: s.fid for alias, s in scope.sources.items() if s.fid is not None}
        sinfo.single_source = len(scope.sources) == 1
        sinfo.multiplied = dict(scope.multiplied)
        padded: set[str] = set()
        aliases = list(scope.sources)
        for j in sinfo.joins:
            kind, right = j.kind.upper(), j.right.split(", ")
            if "LEFT" in kind or "FULL" in kind:
                padded |= set(right)
            if "RIGHT" in kind or "FULL" in kind:
                padded |= set(aliases[: aliases.index(right[0])] if right[0] in aliases else aliases)
        sinfo.padded = frozenset(padded)
        sinfo.out_deps = {name: scope.columns_of([term]) for name, term in scope.out_terms.items()}
        # read off the syntax: evaluating an expression again would analyse its subqueries twice
        made_up: set[str] = set()
        items = [*enumerate(sel.expressions)]
        items += [
            (i, r) for i, e in items for star in [e.find(exp.Star)] if star for r in star.args.get("replace") or ()
        ]
        for i, e in items:
            if any(
                isinstance(n, exp.Window)
                or (isinstance(n, exp.Func) and _func_name(n) in _NONDET_FUNCS)
                or (isinstance(n, exp.Column) and not n.table and norm(n.name) in made_up)
                for n in e.walk(prune=lambda n: isinstance(n, _NESTED))
            ):
                name = e.alias if isinstance(e, exp.Alias) else e.output_name
                made_up.add(norm(name) if name else f"_col_{i}")
        sinfo.made_up = frozenset(made_up)
        if scope.grouped:
            return  # a window over groups does not see the joined rows
        roots = [*sel.expressions, *([sel.args["qualify"]] if sel.args.get("qualify") else [])]
        named = {norm(w.name): w for w in sel.args.get("windows") or ()}
        for w in (
            w for e in roots for w in e.walk(prune=lambda n: isinstance(n, _NESTED)) if isinstance(w, exp.Window)
        ):
            func = w.this.this if isinstance(w.this, exp.Filter) else w.this
            if not _additive(func) or w.find(*_NESTED):
                continue
            over = named.get(norm(w.alias), w) if w.alias else w  # OVER w ... WINDOW w AS (PARTITION BY ...)
            parts = [self._term(scope, p) for p in (over.args.get("partition_by") or [])]
            if parts and scope.props.is_strict_key(parts):
                continue  # partitions of one row
            arg = func.this if func.this is not None else func
            # an average of differences (``i.shipped_at - o.ordered_at``) is one of values of the lines
            for value in _addends(arg, terms=not isinstance(func, exp.Avg)):
                columns = scope.columns_of(self._einfo(scope, value).deps)
                if columns:
                    sinfo.window_sums.append(columns)

    def _prescan(self, sel: exp.Select, scope: _Scope) -> None:
        for e in sel.expressions:
            for c in _columns(e):
                # ``t.x`` in the select list shows that a column named x exists, even when the
                # columns of t are unknown; like a bare ``x`` it takes precedence over an alias x
                scope.input_names.add(norm(c.name))

    # ----------------------------------------------------------------- sources
    def _add_source(self, scope: _Scope, src: _Source) -> None:
        scope.sources[src.alias] = src
        scope.tables[src.alias] = src.tables

    def _source(self, node: exp.Expr, scope: _Scope) -> _Source:
        src = self._source_inner(node, scope)
        if (
            self._local.conventions
            and self._assume("convention")
            and src.kind in ("table", "cte", "subquery", "unknown")
        ):
            src = _conventional(src, self._local.conventions)
        return src

    def _source_inner(self, node: exp.Expr, scope: _Scope) -> _Source:
        alias_node = node.args.get("alias")
        alias = norm(node.alias) if getattr(node, "alias", "") else ""
        col_names = [norm(c.name) for c in (alias_node.columns if isinstance(alias_node, exp.TableAlias) else [])]

        def named(rel: RelType) -> RelType:
            if col_names and not rel.open and len(col_names) == len(rel.columns):
                return _rename_cols(rel, col_names)
            if col_names and not rel.columns:
                return RelType(tuple(col_names), False, Props())
            return rel

        def fresh(prefix: str) -> str:
            self._anon += 1
            return f"_{prefix}{self._anon}"

        if isinstance(node, exp.Table):
            inner = node.this
            if isinstance(inner, exp.Identifier):
                tname = norm(node.name)
                parts = [p.name for p in node.parts]
                rel = None
                kind = "table"
                label = ".".join(norm(p) for p in parts)
                shown = label  # what messages call the relation: its name as written, not the catalog's id for it
                tables: frozenset[str] = frozenset()
                read: int | None = None
                if len(parts) == 1:
                    rel = self._cte_lookup(tname)
                    if rel is not None:
                        kind = "cte"
                        tables = self._cte_tables_lookup(tname) or frozenset()
                        read = self._cte_fid(tname)
                if rel is None:
                    hit = self._local.lookup(parts)
                    if hit is not None:
                        rel, label = hit
                        shown = tname
                        self._tables.add(label)
                        tables = frozenset([label])
                    else:
                        rel = RelType.unknown()
                        kind = "unknown"
                        self._unknown.add(label)
                        self._tables.add(label)
                        tables = frozenset([label])
                        if self._assume("convention"):
                            # a table nobody declared: a convention pack may know its key by its name
                            rel = self._local.assumed(parts)
                if node.args.get("pivots"):
                    rel = RelType.unknown()
                    self._issue("pivot", "PIVOT/UNPIVOT: grain not inferred", node)
                return _mk_source(alias or tname, named(rel), shown, kind, tables, read)
            # table function: TABLE(FLATTEN(...)), GENERATOR(...), UNNEST handled below
            fname = _func_name(inner) if isinstance(inner, exp.Expression) else ""
            rel = _explode_rel(inner, col_names) if isinstance(inner, exp.Expression) else RelType.unknown()
            for c in _columns(inner) if isinstance(inner, exp.Expression) else []:
                self._column(scope, c)
            return _mk_source(alias or fresh("fn"), rel, fname.lower() or "function", "function", frozenset())
        if isinstance(node, exp.Subquery):
            a = alias or fresh("sub")
            rel = self._query(node, scope if node.args.get("lateral") else scope.parent, a, "subquery")
            tables = self._query_tables(node.this)
            return _mk_source(a, named(rel), a, "subquery", tables, self._last_fid)
        if isinstance(node, exp.Lateral):
            a = alias or fresh("lat")
            inner = node.this
            if isinstance(inner, exp.Subquery):
                rel = self._query(inner, scope, a, "subquery")
                return _mk_source(a, named(rel), a, "lateral", self._query_tables(inner), self._last_fid)
            for c in _columns(inner):
                self._column(scope, c)
            return _mk_source(a, _explode_rel(inner, col_names), _func_name(inner).lower(), "lateral", frozenset())
        if isinstance(node, exp.Unnest):
            a = alias or fresh("unnest")
            for x in node.expressions:
                for c in _columns(x):
                    self._column(scope, c)
            cols = list(col_names)
            keys: list[Key] = []
            off = node.args.get("offset")
            if off:  # an identifier, or True; sqlglot writes False for "no WITH OFFSET / ORDINALITY"
                oname = norm(off.name) if isinstance(off, exp.Identifier) else "offset"
                if not cols:
                    cols = [a]
                cols.append(oname)
                keys.append(Key(frozenset([oname]), True, frozenset(["UNNEST WITH OFFSET"])))
            elif not cols:
                cols = [a]
            nn = {k for key in keys for k in key.cols}
            if len(node.expressions) == 1 and (basis := _distinct_elements(node.expressions[0])) is not None:
                # the elements of one generated sequence are all different: the element is a key
                # (of the rows made from one array; of the result if the array is the same for every row)
                keys.append(Key(frozenset([cols[0]]), True, frozenset([basis])))
                if basis == "sequence":
                    nn.add(cols[0])
            rel = RelType(tuple(cols), False, Props(tuple(_prune(keys)), (), frozenset(nn)))
            src = _mk_source(a, rel, "unnest", "unnest", frozenset())
            src.literals = (_literals(node),) * len(rel.columns)
            return src
        if isinstance(node, exp.Values):
            a = alias or fresh("values")
            src = _mk_source(a, named(_values_rel(node, col_names)), "values", "values", frozenset())
            src.literals = tuple(_values_literals(node, len(src.rel.columns)))
            return src
        if isinstance(node, exp.Paren):
            return self._source_inner(node.this, scope)
        self._issue("unsupported", f"unsupported FROM item {type(node).__name__}", node)
        return _mk_source(alias or fresh("src"), RelType.unknown(), "unknown", "unknown", frozenset())

    # ------------------------------------------------------------- expressions
    def _column(self, scope: _Scope, col: exp.Column) -> _EInfo:
        name = norm(col.name)
        table = norm(col.table) if col.table else ""
        if isinstance(col.this, exp.Star):
            return _EInfo(None, det=False)
        if table:
            src = scope.sources.get(table)
            if src is not None:
                if name not in src.cols:
                    if not src.open:
                        self._issue("unknown-column", f"column {table}.{name} not found in {src.name}", col)
                    src.cols[name] = None
                return self._col_info(scope, f"{table}.{name}")
            # struct field access: "table" is really a column
            owners = [s for s in scope.sources.values() if table in s.cols]
            if len(owners) == 1:
                base = self._col_info(scope, f"{owners[0].alias}.{table}")
                deps = frozenset([base.term]) if base.term is not None else frozenset()
                return _EInfo(f"({base.term}.{name})", deps, node=col)
            p = scope.parent
            while p is not None:
                if table in p.sources:
                    term = f"^{table}.{name}"
                    scope.outer_refs.add(f"{table}.{name}")
                    if term not in scope.registered:
                        scope.registered.add(term)
                        scope.props = scope.props.with_fds([FD(frozenset(), frozenset([term]))])
                    return _EInfo(term, frozenset([term]), is_col=True, node=col)
                p = p.parent
            return _EInfo(f"?{table}.{name}", frozenset([f"?{table}.{name}"]), is_col=True, det=False, node=col)

        if name in scope.merged:
            return self._col_info(scope, scope.merged[name])
        alias_expr = scope.aliases.get(name)
        knowers = [s for s in scope.sources.values() if name in s.cols and f"{s.alias}.{name}" not in scope.hidden]
        opens = [s for s in scope.sources.values() if s.open]
        if alias_expr is not None and scope.prefer_alias and name not in scope.expanding:
            declared = any(name in s.rel.columns for s in scope.sources.values())
            if self.dialect == "bigquery" or (not declared and name not in scope.input_names):
                return self._expand_alias(scope, name, alias_expr)
        if len(knowers) >= 1:
            if len(knowers) > 1:
                declaring = [s for s in knowers if name in s.rel.columns]
                if len(declaring) == 1:
                    knowers = declaring
                else:
                    self._issue("ambiguous-column", f"column {name} is ambiguous", col)
            return self._col_info(scope, f"{knowers[0].alias}.{name}")
        if alias_expr is not None and name in scope.expanding:
            scope.cycles += 1
        if alias_expr is not None and name not in scope.expanding and (not opens or scope.prefer_alias):
            return self._expand_alias(scope, name, alias_expr)
        if len(opens) == 1:
            opens[0].cols[name] = None
            return self._col_info(scope, f"{opens[0].alias}.{name}")
        # With several relations whose columns are not all known, the name may be a column of
        # any of them, and a real column takes precedence over a SELECT alias of the same
        # name: the reference stays unresolved rather than being guessed to be the alias.
        p = scope.parent
        while p is not None:
            hits = [s for s in p.sources.values() if name in s.cols]
            if hits or (len(p.sources) == 1 and next(iter(p.sources.values())).open and not scope.sources):
                owner = hits[0] if hits else next(iter(p.sources.values()))
                term = f"^{owner.alias}.{name}"
                scope.outer_refs.add(f"{owner.alias}.{name}")
                if term not in scope.registered:
                    scope.registered.add(term)
                    scope.props = scope.props.with_fds([FD(frozenset(), frozenset([term]))])
                return _EInfo(term, frozenset([term]), is_col=True, node=col)
            p = p.parent
        if scope.sources:
            self._issue("unresolved-column", f"cannot tell which table column {name} belongs to", col)
        return _EInfo(f"?.{name}", frozenset([f"?.{name}"]), is_col=True, det=False, node=col)

    def _expand_alias(self, scope: _Scope, name: str, expr: exp.Expr) -> _EInfo:
        # select-list aliases may refer to each other in long chains; expand each one once per phase
        key = (name, scope.epoch, scope.prefer_alias)
        hit = scope.alias_cache.get(key)
        if hit is None:
            top, cycles = not scope.expanding, scope.cycles
            scope.expanding.add(name)
            try:
                hit = self._einfo(scope, expr, True)
            finally:
                scope.expanding.discard(name)
            if top or scope.cycles == cycles:  # a result cut short by a reference cycle is context-dependent
                scope.alias_cache[key] = hit
        return replace(hit)

    def _col_info(self, scope: _Scope, term: str) -> _EInfo:
        if term.startswith("("):
            return _EInfo(
                term,
                frozenset([term]),
                null_free=term in scope.props.notnull,
                const=scope.props.consts.get(term),
            )
        return _EInfo(
            term,
            frozenset([term]),
            inj="strict",
            strict_null=True,
            null_free=term in scope.props.notnull,
            const=scope.props.consts.get(term),
            is_col=True,
        )

    def _term(self, scope: _Scope, e: exp.Expr) -> str:
        info = self._einfo(scope, e, True)
        return info.term or "(?)"

    def _canon(self, scope: _Scope, e: exp.Expr) -> str:
        c = e.copy()
        if isinstance(c, exp.Column):
            info = self._column(scope, c)
            return info.term or "(?)"
        for col in list(c.find_all(exp.Column)):
            if _inside_query(col, c) or isinstance(col.this, exp.Star):
                continue
            info = self._column(scope, col)
            col.replace(exp.Var(this=info.term or "?"))
        for ident in c.find_all(exp.Identifier):
            if not ident.args.get("quoted"):
                ident.set("this", str(ident.this).lower())
        try:
            text = c.sql(comments=False, unsupported_level=ErrorLevel.IGNORE)
        except Exception:  # noqa: BLE001  # pragma: no cover - generator edge cases: the term only needs a stable name
            text = repr(c)
        return f"({text})"

    def _einfo(self, scope: _Scope, e: exp.Expr, need_term: bool = False) -> _EInfo:
        if self._deadline is not None:
            self._ticks += 1
            if not self._ticks & 255 and time.monotonic() > self._deadline:
                raise _Timeout
        e = _unwrap(e)
        info = self._einfo_inner(scope, e, need_term)
        if info.node is None:
            info.node = e
        if scope.subtotals and not info.is_col:
            # evaluated before subtotal rows put NULL into the columns it reads: it says nothing of them
            info.inj, info.strict_null = None, False
        if info.term is not None and not info.is_col:
            self._register(scope, info)
        return info

    def _children(self, scope: _Scope, e: exp.Expr) -> list[_EInfo]:
        out = []
        for child in e.iter_expressions():
            if isinstance(child, (exp.DataType, exp.Identifier, exp.Var, exp.DataTypeParam)):
                continue
            out.append(self._einfo(scope, child))
        return out

    def _einfo_inner(self, scope: _Scope, e: exp.Expr, need_term: bool) -> _EInfo:
        if isinstance(e, exp.Column):
            if e.name.startswith(DB_VALUE):
                # a value the database would have supplied, written bare: constant, value unknown
                return _EInfo(f"({e.name.lower()})", frozenset())
            return self._column(scope, e)
        lit = _literal(e) if isinstance(e, _LITERAL_NODES) else None
        if lit is not None:
            return _EInfo(f"({lit})" if need_term else None, const=lit, null_free=lit != "NULL")
        if isinstance(e, (exp.Subquery, exp.Exists, exp.Select, exp.SetOperation)) or (
            isinstance(e, exp.In) and e.args.get("query") is not None
        ):
            return self._subquery_expr(scope, e)
        if isinstance(e, exp.Window):
            return self._window(scope, e)
        if isinstance(e, exp.AggFunc):
            return self._aggregate(scope, e)

        def term() -> str | None:
            return self._canon(scope, e) if need_term else None

        if isinstance(e, _SRF_TYPES) or (isinstance(e, exp.Func) and _func_name(e) in _SRF_NAMES):
            # a set-returning function in an expression repeats the row once per element
            kids = self._children(scope, e)
            deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
            scope.exploded = True
            return _EInfo(term(), deps, det=False)

        if isinstance(e, (exp.Cast, exp.TryCast)):
            inner = self._einfo(scope, e.this)
            to = e.args.get("to")
            tname = to.this.name if isinstance(to, exp.DataType) and hasattr(to.this, "name") else str(to)
            ok = inner.inj is not None and tname.upper() not in _LOSSY_TYPES
            if ok and not inner.const and not self._assume("cast"):
                ok = False
            is_try = type(e) is exp.TryCast or bool(e.args.get("safe"))
            return _EInfo(
                term(),
                inner.deps,
                inj=("lax" if is_try else inner.inj) if ok else None,
                strict_null=inner.strict_null,
                null_free=inner.null_free and not is_try,
                const=_cast_literal(e, inner.const) if inner.const is not None else None,
                det=inner.det,
                window=inner.window,
                assumptions=inner.assumptions | (frozenset(["assume:cast"]) if ok else frozenset()),
            )
        if isinstance(e, exp.Encode) and (e.args.get("charset") is None or _literal(e.args["charset"]) is not None):
            # TO_UTF8(x), ENCODE(x, 'utf-8'): the bytes of a string, one encoding per string
            inner = self._einfo(scope, e.this)
            return replace(inner, term=term(), is_col=False, const=None, node=None)
        if isinstance(e, exp.Func) and _func_name(e) in _HASH_FUNCS:
            kids = self._children(scope, e)
            real = [k for k in kids if k.const is None]
            deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
            det = all(k.det for k in kids)
            ok = self._assume("hash") and len(real) >= 1 and all(k.inj for k in real)
            inj = None
            strict_null = False
            null_free = bool(kids) and all(k.null_free for k in kids)
            if ok and len(real) == 1:
                inj, strict_null = real[0].inj, real[0].strict_null
            elif ok and _func_name(e) == "HASH":
                inj = "strict" if all(k.inj == "strict" for k in real) else None
                null_free = True
            return _EInfo(
                term(), deps, inj=inj, strict_null=strict_null, null_free=null_free, det=det,
                window=any(k.window for k in kids),
                assumptions=frozenset().union(*[k.assumptions for k in real], ["assume:hash"]) if inj else frozenset(),
            )  # fmt: skip
        if isinstance(e, exp.ConcatWs):
            # CONCAT_WS skips NULL arguments: ('a', NULL, 'b') and ('a', 'b', NULL) give the same
            # string, so it is injective only over parts that are never NULL
            sep, parts_nodes = (e.expressions[0], e.expressions[1:]) if e.expressions else (None, [])
            sep_lit = _literal(sep) if sep is not None else None
            kids = [self._einfo(scope, p) for p in parts_nodes]
            deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
            if sep is not None:
                deps |= self._einfo(scope, sep).deps
            real = [k for k in kids if k.const is None]
            det = all(k.det for k in kids)
            inj = None
            null_free = sep_lit not in (None, "NULL")  # NULL only when the separator is
            if (
                real and all(k.inj and k.null_free for k in real) and sep_lit not in (None, "NULL", "''")
                and (len(real) == 1 or self._assume("concat"))
            ):  # fmt: skip
                inj = "strict"
            assumptions: frozenset[str] = frozenset()
            if inj:
                assumptions = frozenset().union(*[k.assumptions for k in real])
                if len(real) > 1:
                    assumptions |= frozenset(["assume:concat"])
            return _EInfo(term(), deps, inj=inj, null_free=null_free, det=det, window=any(k.window for k in kids),
                          assumptions=assumptions)  # fmt: skip
        if isinstance(e, (exp.DPipe, exp.Concat)):
            parts_nodes = _concat_parts(e)
            kids = [self._einfo(scope, p) for p in parts_nodes]
            deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
            real = [k for k in kids if k.const is None]
            parts_null_free = all(k.null_free for k in kids)
            det = all(k.det for k in kids)
            inj = None
            strict_null = False
            # NULL-propagating (any NULL part makes the result NULL) or NULL-as-empty-string; the
            # latter is injective only over parts that are never NULL: (NULL, 'b') and ('', 'b') collide
            null_propagating = not self._concat_skips_nulls(e)
            null_free = parts_null_free or (not null_propagating and any(k.null_free for k in kids))
            if real and all(k.inj for k in real) and _separated(kids):
                if len(real) == 1 and (null_propagating or parts_null_free):
                    inj, strict_null = real[0].inj, real[0].strict_null
                elif len(real) > 1 and self._assume("concat"):
                    if parts_null_free:
                        inj, strict_null = "strict", all(k.strict_null for k in real)
                    elif null_propagating:
                        inj, strict_null = "lax", all(k.strict_null for k in real)
            assumptions = frozenset()
            if inj:
                assumptions = frozenset().union(*[k.assumptions for k in real])
                if len(real) > 1:
                    assumptions |= frozenset(["assume:concat"])
            return _EInfo(term(), deps, inj=inj, strict_null=strict_null, null_free=null_free, det=det,
                          window=any(k.window for k in kids), assumptions=assumptions)  # fmt: skip
        if isinstance(e, exp.Coalesce) or (isinstance(e, exp.Func) and _func_name(e) in ("IFNULL", "NVL")):
            args = [e.this, *list(e.expressions)] if isinstance(e, exp.Coalesce) else list(e.args.values())
            args = [a for a in args if isinstance(a, exp.Expression)]
            kids = [self._einfo(scope, a) for a in args]
            deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
            null_free = any(k.null_free for k in kids)
            det = all(k.det for k in kids)
            inj = None
            assumptions = frozenset()
            if (
                len(kids) == 2
                and kids[1].const not in (None, "NULL")
                and kids[0].inj == "strict"
                and self._assume("coalesce")
                # the literal cannot be taken for a value that never occurs where the query wrote it there itself
                and (kids[0].null_free or not self._collides(scope, args[0], args[1]))
            ):
                inj = "strict"
                assumptions = kids[0].assumptions | frozenset(["assume:coalesce"])
            t = term()
            if need_term and len(kids) == 2 and kids[0].is_col and kids[1].is_col:
                # FULL JOIN merged key columns are registered under this spelling
                t = f"(COALESCE({kids[0].term}, {kids[1].term}))"
                rev = f"(COALESCE({kids[1].term}, {kids[0].term}))"
                if rev in scope.full_terms and t not in scope.full_terms:
                    t = rev  # the two sides are equal wherever both are present, so the order is immaterial
            return _EInfo(t, deps, inj=inj, null_free=null_free, det=det, window=any(k.window for k in kids),
                          assumptions=assumptions)  # fmt: skip
        if isinstance(e, exp.Nullif):
            inner = self._einfo(scope, e.this)
            other = self._einfo(scope, e.expression)
            ok = inner.inj is not None and other.const is not None
            return _EInfo(term(), inner.deps | other.deps, inj="lax" if ok else None, strict_null=inner.strict_null,
                          det=inner.det and other.det, window=inner.window, assumptions=inner.assumptions)  # fmt: skip
        if isinstance(e, exp.Neg):
            inner = self._einfo(scope, e.this)
            return replace(inner, term=term(), is_col=False, const=None, node=None)
        if isinstance(e, (exp.Add, exp.Sub)):
            a, b = self._einfo(scope, e.this), self._einfo(scope, e.expression)
            var, lit_side = (a, b) if b.const not in (None, "NULL") else (b, a)
            if lit_side.const not in (None, "NULL") and var.const is None:
                return _EInfo(term(), var.deps, inj=var.inj, strict_null=var.strict_null, null_free=var.null_free,
                              det=var.det, window=var.window, assumptions=var.assumptions)  # fmt: skip
            return _EInfo(term(), a.deps | b.deps, null_free=a.null_free and b.null_free, det=a.det and b.det,
                          window=a.window or b.window)  # fmt: skip
        if isinstance(e, exp.Is):
            kids = self._children(scope, e)
            deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
            return _EInfo(
                term(), deps, null_free=True, det=all(k.det for k in kids), window=any(k.window for k in kids)
            )
        if isinstance(e, exp.Not) and isinstance(e.this, exp.Is):
            inner = self._einfo(scope, e.this)
            return replace(inner, term=term(), is_col=False, node=None)

        kids = self._children(scope, e)
        deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
        det = all(k.det for k in kids)
        if isinstance(e, exp.Func) and _func_name(e) in _NONDET_FUNCS:
            det = False
        flag = self._dedup_flag(scope, e) if need_term else None
        if flag is not None:
            return _EInfo(term(), deps, null_free=True, det=det, window=any(k.window for k in kids), flag=flag)
        null_free = False
        if isinstance(e, (exp.Binary, exp.Not, exp.Upper, exp.Lower, exp.Trim)) and not isinstance(
            e, (exp.Div, exp.Mod, exp.IntDiv)
        ):
            null_free = bool(kids) and all(k.null_free for k in kids)
        elif isinstance(e, (exp.Case, exp.If)):
            null_free = _case_null_free(e, lambda x: self._einfo(scope, x).null_free)
        elif isinstance(e, (exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentTime)):
            null_free = True
        return _EInfo(term(), deps, null_free=null_free, det=det, window=any(k.window for k in kids))

    def _dedup_flag(self, scope: _Scope, e: exp.Expr) -> frozenset[str] | None:
        """The partition terms P when ``e`` is ``rn = 1`` (``rn <= 1``, ``rn < 2``) for a row number over P.

        ``ROW_NUMBER() OVER (PARTITION BY P ORDER BY ...) = 1 AS is_latest`` is TRUE on exactly one
        row of each partition and never NULL, so among the rows where the flag is TRUE, P is a key.
        ``rn`` is the window itself or a column that carries one (a key (P, rn) built by ROW_NUMBER).
        ``CASE WHEN rn = 1 THEN TRUE ELSE FALSE END`` and ``IF(rn = 1, TRUE, FALSE)`` are the same flag.
        """
        if isinstance(e, exp.Case):
            ifs = e.args.get("ifs") or []
            if len(ifs) == 1 and e.args.get("this") is None and _literal(ifs[0].args["true"]) == "TRUE" \
                    and e.args.get("default") is not None and _literal(e.args["default"]) == "FALSE":  # fmt: skip
                return self._dedup_flag(scope, _unwrap(ifs[0].this))
            return None
        if isinstance(e, exp.If):
            if (
                _literal(e.args["true"]) == "TRUE"
                and e.args.get("false") is not None
                and _literal(e.args["false"]) == "FALSE"
            ):
                return self._dedup_flag(scope, _unwrap(e.this))
            return None
        var = _at_most_one(e)
        if var is None and isinstance(e, exp.EQ):
            la, lb = _literal(e.this), _literal(e.expression)
            if la == "1" and lb is None:
                var = e.expression
            elif lb == "1" and la is None:
                var = e.this
        if var is None:
            return None
        info = self._einfo(scope, var, True)
        if info.term is None:
            return None
        for k in scope.props.keys:
            if info.term in k.cols and "ROW_NUMBER" in k.basis and k.strict:
                return k.cols - {info.term}
        return None

    def _concat_skips_nulls(self, e: exp.Expr) -> bool:
        """Does this concatenation treat a NULL part as an empty string (instead of returning NULL)?

        PostgreSQL, DuckDB, SQL Server and friends do so for ``CONCAT`` (sqlglot marks those
        ``coalesce``), Oracle for both ``CONCAT`` and ``||``.  Elsewhere both return NULL.
        """
        if self.dialect == "oracle":
            return True
        coalescing = Dialect.get_or_raise(self.dialect).CONCAT_COALESCE
        return any(isinstance(n, exp.Concat) and (coalescing or bool(n.args.get("coalesce"))) for n in _concat_ops(e))

    def _subquery_expr(self, scope: _Scope, e: exp.Expr) -> _EInfo:
        self._anon += 1
        tag = f"(subquery#{self._anon})"
        deps: set[str] = set()
        queries: list[exp.Expr] = [e] if isinstance(e, (exp.Select, exp.SetOperation)) else []
        if isinstance(e, exp.Subquery):
            queries = [e]
        elif isinstance(e, exp.Exists):
            queries = [e.this]
        elif isinstance(e, exp.In):
            deps |= self._einfo(scope, e.this).deps
            queries = [e.args["query"]]
        for q in queries:
            # analyse for nested joins / diagnostics; correlated refs resolve through ``scope``
            self._query(q, scope, "subquery", "subquery")
            for c in q.find_all(exp.Column):
                if c.table and norm(c.table) in scope.sources and not _shadowed(c, q, norm(c.table)):
                    deps.add(self._column(scope, exp.column(c.name, c.table)).term or "?")
        return _EInfo(tag, frozenset(deps), null_free=isinstance(e, exp.Exists))

    def _aggregate(self, scope: _Scope, e: exp.AggFunc) -> _EInfo:
        if not scope.grouped:
            # an aggregate outside a grouped scope (e.g. inside a window spec)
            kids = self._children(scope, e)
            deps = frozenset().union(*[k.deps for k in kids]) if kids else frozenset()
            return _EInfo(None, deps, det=False, window=True)
        term = self._canon(scope, e)
        null_free = isinstance(e, exp.Count) or _func_name(e) == "COUNT"
        if isinstance(e, exp.CountIf) or _func_name(e) in ("COUNT_IF", "COUNTIF"):
            # 0 when no row qualifies in BigQuery, Snowflake, Trino, Spark; DuckDB returns NULL for a
            # group in which the condition is NULL on every row
            null_free = self.dialect != "duckdb"
        return _EInfo(term, frozenset([term]), null_free=null_free, agg=True)

    def _window(self, scope: _Scope, w: exp.Window) -> _EInfo:
        term = self._canon(scope, w)
        func = w.this
        if isinstance(func, (exp.IgnoreNulls, exp.RespectNulls)):
            func = func.this
        null_free = isinstance(func, (exp.RowNumber, exp.Rank, exp.DenseRank, exp.Count, exp.Ntile))
        info = _EInfo(term, frozenset([term]), null_free=null_free, det=False, window=True)
        if term in scope.registered:
            return info
        parts = [self._term(scope, p) for p in (w.args.get("partition_by") or [])]
        order = w.args.get("order")
        orders = [
            self._term(scope, o.this if isinstance(o, exp.Ordered) else o) for o in (order.expressions if order else [])
        ]
        if isinstance(w.args.get("alias"), exp.Identifier) and not parts and order is None:
            return info  # named window: definition not resolved
        pset = frozenset(parts)
        numbering = isinstance(func, exp.RowNumber)
        if isinstance(func, _RANKS) and orders and scope.props.is_strict_key(pset | frozenset(orders)):
            numbering = True
        if isinstance(func, _RANKS) and orders and all(not t.startswith("(?") for t in parts + orders):
            # T-RANK-PEERS: rows of one partition with the same rank are peers, and peers agree on every
            # ORDER BY value (NULLs as equal); the rank in turn is a function of those values.  So
            # ``RANK() ... = 1`` fixes the ORDER BY columns within a partition: the latest load, the
            # latest version of each entity.
            basis = frozenset(["RANK peers"])
            scope.props = scope.props.with_fds(
                [FD(pset | {term}, frozenset(orders), basis=basis), FD(pset | frozenset(orders), frozenset([term]))]
            )
        if numbering:
            label = "ROW_NUMBER" if isinstance(func, exp.RowNumber) else "RANK over a key"
            scope.props = scope.props.with_keys([Key(pset | {term}, True, frozenset([label]))])
        elif isinstance(func, exp.Lead) and isinstance(w.this, exp.Lead) and order is not None:
            self._lead_range(scope, w, func, pset, term)
        elif isinstance(func, exp.Count) and order is None and w.args.get("spec") is None:
            arg = func.this
            if isinstance(arg, exp.Star) or _literal(arg) not in (None, "NULL"):
                cond = Cond(term, "=", "1", key=Key(pset, True, frozenset(["COUNT(*) OVER = 1"])))
                scope.props = replace(scope.props, conds=(*scope.props.conds, cond))
        if (
            isinstance(func, _WHOLE_PARTITION_AGGS)
            and order is None
            and w.args.get("spec") is None
            and not any(t.startswith("(?") for t in parts)
        ):
            # T-WINDOW-AGG: without ORDER BY and frame the aggregate is taken over the whole partition,
            # so every row of a partition holds the same value
            scope.props = scope.props.with_fds([FD(pset, frozenset([term]), basis=frozenset(["window aggregate"]))])
        return info

    def _lead_range(self, scope: _Scope, w: exp.Window, lead: exp.Lead, pset: frozenset[str], term: str) -> None:
        """``LEAD(d [, 1 [, default]]) OVER (PARTITION BY P ORDER BY d)``: ``[d, LEAD)`` ranges do not overlap.

        Only the offset 1, an ascending ORDER BY whose first term is ``d`` itself and a
        deterministic ``d``.  Ties in (P, d) are harmless (see :class:`~grainlint.props.Range`).
        """
        offset = lead.args.get("offset")
        if offset is not None and _literal(offset) != "1":
            return
        first = w.args["order"].expressions[0] if w.args["order"].expressions else None
        if first is None or (isinstance(first, exp.Ordered) and first.args.get("desc")):
            return
        lo = self._einfo(scope, lead.this, True)
        o = self._einfo(scope, first.this if isinstance(first, exp.Ordered) else first, True)
        if lo.term is None or lo.term != o.term or not lo.det or lo.window or lo.term in pset:
            return
        # No key on (P, lo) is needed: sorted by lo, each range ends where the next starts, so tied
        # rows get the empty range [lo, lo) except the last of them.  A NULL hi (the open end) is
        # only on the row with the greatest non-NULL lo: it is the last row, or under NULLS LAST
        # the row followed by the NULL-lo rows, which match nothing.
        st = scope.props.key_status(pset | {lo.term})
        rng = Range(pset, lo.term, term, frozenset(["LEAD validity range"]) | (st[1] if st else frozenset()))
        scope.props = replace(scope.props, ranges=(*scope.props.ranges, rng))

    def _range_match(self, scope: _Scope, conds: Sequence[exp.Expr], ralias: str, rp: Props,
                     r_eq: Sequence[tuple[str, bool]], pinned_only: bool = True) -> tuple[Range, str] | None:  # fmt: skip
        """A range of ``ralias`` that the join condition tests: ``r.lo <= v AND v < r.hi``.

        With ``pinned_only`` the equalities of the join must also fix the range's partition, so
        that at most one row of ``ralias`` matches; without it any tested range is returned (at
        most one row *per partition* matches).

        ``v`` is one deterministic value from the other side.  The upper bound must be strict
        (``v <= r.hi`` matches the boundary value in two ranges); ``(v < r.hi OR r.hi IS NULL)``
        is accepted for the open-ended last range.  Returns the range and ``v``'s term.
        """
        if not rp.ranges:
            return None
        lower: dict[str, set[str]] = {}
        upper: dict[str, set[str]] = {}

        def bound(c: exp.Expr) -> tuple[str, _EInfo, str, _EInfo, str] | None:
            """``(op, small, small.term, big, big.term)`` with op ``<`` or ``<=`` for a comparison of two usable values."""
            if not isinstance(c, (exp.LT, exp.LTE, exp.GT, exp.GTE)):
                return None
            a, b = self._einfo(scope, c.this, True), self._einfo(scope, c.expression, True)
            if a.term is None or b.term is None:
                return None
            if any(not x.det or x.window or self._side(scope, x, ralias) == "M" for x in (a, b)):
                return None
            op = "<" if isinstance(c, (exp.LT, exp.GT)) else "<="
            return (op, a, a.term, b, b.term) if isinstance(c, (exp.LT, exp.LTE)) else (op, b, b.term, a, a.term)

        def other(x: _EInfo) -> bool:
            return self._side(scope, x, ralias) in ("L", "N")

        def mine(x: _EInfo) -> bool:
            return x.is_col and self._side(scope, x, ralias) == "R"

        for raw in conds:
            c = _unwrap(raw)
            if isinstance(c, exp.Or):
                # (v < r.hi OR r.hi IS NULL): the last range is open-ended
                parts = [_unwrap(c.this), _unwrap(c.expression)]
                for cmp_, nul in (parts, parts[::-1]):
                    test = _null_test(nul)
                    if test is None or test[1]:
                        continue
                    b = bound(cmp_)
                    if b is None or b[0] != "<" or not mine(b[3]) or not other(b[1]):
                        continue
                    if self._einfo(scope, test[0], True).term == b[4]:
                        upper.setdefault(b[4], set()).add(b[2])
                continue
            b = bound(c)
            if b is None:
                continue
            op, small, small_term, big, big_term = b
            if mine(small) and other(big):
                lower.setdefault(small_term, set()).add(big_term)  # r.lo <= v (or <)
            elif op == "<" and mine(big) and other(small):
                upper.setdefault(big_term, set()).add(small_term)  # v < r.hi
        if not lower or not upper:
            return None
        pinned = rp.closure([t for t, _ in r_eq], assume_nn=[t for t, ns in r_eq if not ns])
        for rng in rp.ranges:
            common = lower.get(rng.lo, set()) & upper.get(rng.hi, set())
            if common and (not pinned_only or pinned.has_all(rng.part)):
                return rng, min(common)
        return None

    def _register(self, scope: _Scope, info: _EInfo) -> None:
        term = info.term
        if term is None or term in scope.registered:
            return
        scope.registered.add(term)
        scope.term_deps[term] = info.deps - {term}
        if scope.subtotals:
            # Subtotal rows hold NULL in grouping columns *after* expressions over them were
            # evaluated, so an expression is neither a function of the columns it reads nor
            # NULL-free there.  Only "an aggregate that is never NULL" survives.
            scope.term_fds[term] = []
            if info.agg and info.null_free:
                scope.props = scope.props.with_notnull([term])
                scope.counts.add(term)
            return
        fds: list[FD] = []
        if info.agg:
            fds.append(FD(scope.group_terms, frozenset([term])))
        elif info.det and not info.window:
            fds.append(FD(info.deps, frozenset([term])))
            if info.inj and info.deps and not info.agg:
                fds.append(FD(frozenset([term]), info.deps, lax=info.inj == "lax", nn_rhs=info.strict_null,
                              basis=info.assumptions))  # fmt: skip
        scope.term_fds[term] = fds
        p = scope.props.with_fds(fds)
        if info.null_free:
            p = p.with_notnull([term])
        if info.flag is not None:
            cond = Cond(term, "=", "TRUE", key=Key(info.flag, True, frozenset(["ROW_NUMBER = 1 flag"])))
            p = replace(p, conds=(*p.conds, cond))
        if info.const == "NULL" and not info.deps:
            p = replace(p, conds=(*p.conds, Cond(term, "null", None)))  # a remark, see Cond
        if info.const is not None and info.const != "NULL":
            consts = dict(p.consts)
            consts[term] = info.const
            p = replace(p, consts=consts)
        scope.props = p

    # ------------------------------------------------------------------ filters
    def _facts(self, scope: _Scope, cond: exp.Expr | None) -> list[_Fact]:
        out: list[_Fact] = []
        for raw in _conjuncts(cond):
            c = _unwrap(raw)
            if isinstance(c, (exp.EQ, exp.NullSafeEQ)):
                null_safe = isinstance(c, exp.NullSafeEQ)
                a = self._einfo(scope, c.this, True)
                b = self._einfo(scope, c.expression, True)
                if a.const is not None and b.const is None:
                    a, b = b, a
                if b.const is not None and a.const is None:
                    out.append(_Fact("is_null" if b.const == "NULL" and null_safe else "const", a, value=b.const))
                elif a.const is None:
                    if not b.deps and b.det and not b.window:
                        out.append(_Fact("const", a, value=None))
                    elif not a.deps and a.det and not a.window:
                        out.append(_Fact("const", b, value=None))
                    else:
                        out.append(_Fact("eq", a, b, null_safe=null_safe))
            elif isinstance(c, exp.Or) and (pair := _null_safe_or(c)) is not None:
                # a = b OR (a IS NULL AND b IS NULL): the long spelling of IS NOT DISTINCT FROM
                x, y = pair
                out.append(_Fact("eq", self._einfo(scope, x, True), self._einfo(scope, y, True), null_safe=True))
            elif isinstance(c, exp.Func) and _func_name(c) == "EQUAL_NULL" and len(c.expressions) == 2:
                a = self._einfo(scope, c.expressions[0], True)
                b = self._einfo(scope, c.expressions[1], True)
                out.append(_Fact("eq", a, b, null_safe=True))
            elif (null_test := _null_test(c)) is not None:
                operand, negated = null_test
                out.append(_Fact("not_null" if negated else "is_null", self._einfo(scope, operand, True)))
            elif isinstance(c, exp.Is) and not c.args.get("negate"):
                a = self._einfo(scope, c.this, True)
                rhs = _literal(c.expression)
                if rhs in ("TRUE", "FALSE"):
                    out.append(_Fact("const", a, value=rhs))
                else:
                    out.append(_Fact("other", deps=a.deps))
            elif (
                isinstance(c, exp.In)
                and c.args.get("query") is None
                and len(c.expressions) == 1
                and _literal(c.expressions[0])
            ):
                out.append(_Fact("const", self._einfo(scope, c.this, True), value=_literal(c.expressions[0])))
            elif (
                isinstance(c, (exp.LT, exp.LTE, exp.GT, exp.GTE))
                and (rn := self._row_number_bound(scope, c)) is not None
            ):
                out.append(_Fact("const", rn, value="1"))
            elif isinstance(c, (exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NEQ, exp.Like, exp.ILike, exp.In, exp.Between)):
                operands = [c.this] + [
                    x for x in (c.args.get("expression"), c.args.get("low"), c.args.get("high")) if x is not None
                ]
                infos = [self._einfo(scope, o, True) for o in operands]
                out.extend(
                    _Fact("not_null", i)
                    for i in infos
                    if i.term is not None and i.const is None and (i.is_col or i.strict_null)
                )
                deps = frozenset().union(*[i.deps for i in infos])
                rt = None
                if isinstance(c, (exp.LT, exp.LTE, exp.GT, exp.GTE)) and len(infos) == 2:
                    rt = (infos[0].deps, infos[1].deps)
                elif isinstance(c, exp.Between) and len(infos) == 3:
                    rt = (infos[0].deps, infos[1].deps | infos[2].deps)
                out.append(_Fact("other", deps=deps, range_terms=rt))
                if isinstance(c, exp.In) and c.args.get("query") is not None:
                    self._einfo(scope, c)
            elif isinstance(c, exp.Column) or (isinstance(c, exp.Not) and isinstance(_unwrap(c.this), exp.Column)):
                neg = isinstance(c, exp.Not)
                out.append(
                    _Fact(
                        "const",
                        self._einfo(scope, _unwrap(c.this) if neg else c, True),
                        value="FALSE" if neg else "TRUE",
                    )
                )
            else:
                info = self._einfo(scope, c)
                out.append(_Fact("other", deps=info.deps))
        return out

    def _row_number_bound(self, scope: _Scope, c: exp.Expr) -> _EInfo | None:
        """``rn <= 1`` / ``rn < 2`` / ``1 >= rn`` on a ROW_NUMBER term mean ``rn = 1``."""
        var = _at_most_one(c)
        if var is None:
            return None
        info = self._einfo(scope, var, True)
        if info.term is None:
            return None
        if _is_row_number(info.node) or any(
            k.cols and info.term in k.cols and "ROW_NUMBER" in k.basis for k in scope.props.keys
        ):
            return info
        if isinstance(info.node, exp.Window) and isinstance(info.node.this, _RANKS):
            return info  # ranks start at 1 as well
        return None

    def _apply(self, props: Props, facts: Sequence[_Fact]) -> Props:
        for f in facts:
            if f.a is None:  # an "other" fact: nothing to apply
                continue
            if f.kind == "eq":
                if f.b is None:
                    continue
                a, b = f.a.term, f.b.term
                if a is None or b is None or a == b:
                    continue
                props = props.with_fds([FD(frozenset([a]), frozenset([b])), FD(frozenset([b]), frozenset([a]))])
                if not f.null_safe:
                    nn = {a, b}
                    for i in (f.a, f.b):
                        if i.strict_null:
                            nn |= i.deps
                    props = props.with_notnull(nn)
                va, vb = props.consts.get(a), props.consts.get(b)
                if (va is None) != (vb is None):
                    consts = dict(props.consts)
                    if vb is not None:
                        consts[a] = vb
                    elif va is not None:
                        consts[b] = va
                    props = replace(props, consts=consts)
            elif f.kind == "const":
                t = f.a.term
                if t is None:
                    continue
                props = props.with_const(t, f.value)
                nn = {t} | (f.a.deps if f.a.strict_null else frozenset())
                if f.value != "NULL":
                    props = props.with_notnull(nn)
                if f.value is not None:
                    props = props.activate(t, "=", f.value)
            elif f.kind == "is_null":
                t = f.a.term
                if t is None:
                    continue
                props = props.with_fds([FD(frozenset(), frozenset([t]))])
                props = props.activate(t, "is_null", None)
            elif f.kind == "not_null":
                t = f.a.term
                if t is None:
                    continue
                props = props.with_notnull({t} | (f.a.deps if f.a.strict_null else frozenset()))
        return props

    def _filter(self, scope: _Scope, cond: exp.Expr) -> list[_Fact]:
        facts = self._facts(scope, cond)
        scope.props = _reduce(self._apply(scope.props, facts))
        scope.epoch += 1
        return facts

    def _anti_joins(self, scope: _Scope, sinfo: SelectInfo, facts: Sequence[_Fact]) -> None:
        """``LEFT JOIN r ... WHERE r.key IS NULL`` keeps only unmatched left rows: it cannot multiply them."""
        nulls = {f.a.term for f in facts if f.kind == "is_null" and f.a is not None and f.a.term}
        for ji in sinfo.joins:
            hit = sorted(nulls & ji.probe)
            if not hit or ji.cardinality in ("one_to_one", "many_to_one"):
                continue
            ji.cardinality = "anti"
            ji.severity = "info"
            ji.message = (
                f"anti join: {_show(hit[0])} IS NULL keeps only the left rows without a match in {ji.right}; "
                "no rows are multiplied"
            )
            for a in [a for a, j in scope.multiplied.items() if j is ji]:
                del scope.multiplied[a]

    # -------------------------------------------------------------------- joins
    def _joins(self, scope: _Scope, joins: list[exp.Join], sel: exp.Select, sinfo: SelectInfo) -> None:
        """Process the join list, honouring that JOIN binds tighter than the comma.

        ``FROM a, b RIGHT JOIN c ON ...`` means ``a x (b RIGHT JOIN c)``.  For
        inner, left and cross joins that equals the left-deep reading, so only
        comma groups containing a RIGHT or FULL join are evaluated on their own.
        (Dialects where comma and JOIN have equal precedence make sqlglot emit
        ``kind="CROSS"`` for commas, which keeps everything left-deep.)
        """
        i = 0
        while i < len(joins):
            comma = _is_comma(joins[i])
            end = i + 1
            if comma:
                while end < len(joins) and not _is_comma(joins[end]):
                    end += 1
            group = joins[i:end]
            if comma and any((g.side or "").upper() in ("RIGHT", "FULL") for g in group[1:]):
                self._join_group(scope, group, sel, sinfo)
            else:
                for g in group:
                    self._join(scope, g, sel, sinfo)
            i = end

    def _join_group(self, scope: _Scope, group: list[exp.Join], sel: exp.Select, sinfo: SelectInfo) -> None:
        sub = _Scope(scope)
        sub.input_names = scope.input_names
        head = self._source(group[0].this, scope)
        self._add_source(sub, head)
        sub.props = _prefixed(head)
        for g in group[1:]:
            self._join(sub, g, sel, sinfo)
        left_aliases = list(scope.sources)
        lp = scope.props
        gp = sub.props
        l_wild = [f"{a}.*" for a in left_aliases]
        g_wild = [f"{a}.*" for a in sub.sources]
        if sub.outer_refs:
            # correlated with earlier FROM items: the group's facts hold per outer row only
            gk = [k for k in gp.keys if ALL not in k.cols and not any(c.startswith("^") for c in k.cols)]
            keys = [composite(a, b) for a in [k for k in lp.keys if ALL not in k.cols][:4] for b in gk[:4]]
            fds = _dedupe_fds(lp.fds + tuple(lp.keys_as_fds(l_wild)))
            nn = lp.notnull | frozenset(c for c in gp.notnull if not c.startswith("^"))
            p = Props(tuple(_prune(keys)), fds, nn, dict(lp.consts), _conds_as_fd(lp, l_wild))
        else:
            p = _product(lp, gp, l_wild, g_wild)
        for src in sub.sources.values():
            self._add_source(scope, src)
        scope.merged.update(sub.merged)
        scope.hidden |= sub.hidden
        scope.registered |= sub.registered
        scope.term_fds.update(sub.term_fds)
        scope.term_deps.update(sub.term_deps)
        scope.props = p
        pos = position(group[0]) if "start" in group[0].meta else position(group[0].this)
        end = position(group[0].this)
        single = gp.single_row or lp.single_row
        sinfo.joins.append(JoinInfo(
            repeated_keys=() if single else lp.keys + gp.keys, joined_keys=p.keys,
            kind="cross", cardinality="many_to_one" if gp.single_row else "one_to_many" if lp.single_row else "cross",
            left=", ".join(left_aliases), right=", ".join(sub.sources), right_name=head.name, on=[],
            left_unique=None, right_unique=None, left_grain=format_keys(_display_keys(lp.keys)),
            right_grain=format_keys(_display_keys(gp.keys)),
            message=("cross join with a single-row relation; grain is preserved" if single else
                     f"cross join with ({', '.join(sub.sources)}): every left row is paired with every row of that join"),
            severity="info" if single else "warning", scope=sinfo.name, start=pos[0] if pos else None,
            end=end[1] if end else None, left_tables=sorted(set().union(*[scope.tables.get(a, frozenset()) for a in left_aliases])),
            right_tables=sorted(set().union(*[s.tables for s in sub.sources.values()])),
        ))  # fmt: skip

    def _nested_join(self, scope: _Scope, j: exp.Join, sinfo: SelectInfo) -> None:
        """``a JOIN (b JOIN c ON ...) ON ...``: the right side is itself a join.

        Its tables become visible, but nothing is claimed about the result:
        re-associating the joins is only valid for inner joins, so the grain
        is reported as unknown rather than guessed.
        """
        left_aliases = list(scope.sources)
        lp = scope.props
        head, nested = _flatten_from(j.this)
        nodes = [head]
        while nested:
            n = nested.pop(0)
            h, more = _flatten_from(n.this)
            nodes.append(h)
            nested = more + nested
        srcs = [self._source(n, scope) for n in nodes]
        for src in srcs:
            self._add_source(scope, src)
        scope.props = Props()
        scope.epoch += 1
        self._issue("nested-join", "a parenthesised join on the right side of a join: grain not inferred", j)
        info = self._join_info(scope, j, sinfo, "inner", "unknown", left_aliases, srcs[0], [], None, None, lp, Props())
        info.right = ", ".join(s.alias for s in srcs)
        info.right_tables = sorted(set().union(*[s.tables for s in srcs]))
        info.message = (
            f"unknown-granularity join: the right side is a parenthesised join of ({info.right}); "
            "its cardinality is not analysed"
        )
        sinfo.joins.append(info)

    def _join(self, scope: _Scope, j: exp.Join, sel: exp.Select, sinfo: SelectInfo) -> None:
        if _flatten_from(j.this)[1]:
            self._nested_join(scope, j, sinfo)
            return
        side = (j.side or "").upper()
        kind = (j.kind or "").upper()
        method = (j.method or "").upper()
        left_aliases = list(scope.sources)
        using = [norm(i.name) for i in (j.args.get("using") or [])]
        right = self._source(j.this, scope)
        natural = method == "NATURAL"
        if natural:
            lcols = {c for a in left_aliases for c in scope.sources[a].cols}
            if not right.open and all(not scope.sources[a].open for a in left_aliases):
                using = [c for c in right.rel.columns if c in lcols]
            else:
                using = []
        using_left: dict[str, str] = {}
        for name in using:
            info = self._column(scope, exp.column(name))
            using_left[name] = info.term or f"?.{name}"
        lp = scope.props
        self._add_source(scope, right)
        rp = _prefixed(right)

        if kind in ("SEMI", "ANTI"):
            on = j.args.get("on")
            if on is not None:
                self._facts(scope, on)
            del scope.sources[right.alias]
            scope.props = lp
            sinfo.joins.append(
                self._join_info(scope, j, sinfo, "semi", "semi", left_aliases, right, [], None, None, lp, rp)
            )
            return

        on_expr = j.args.get("on")
        mc = j.args.get("match_condition")
        facts = self._facts(scope, on_expr) + (self._facts(scope, mc) if mc is not None else [])
        for name in using:
            a = self._col_info(scope, using_left[name])
            right.cols.setdefault(name)
            b = self._col_info(scope, f"{right.alias}.{name}")
            facts.append(_Fact("eq", a, b))
        has_condition = bool(facts)
        explicit_inner = has_condition or natural
        where_facts: list[_Fact] = []
        jtype = "inner"
        if right.kind in ("lateral", "unnest", "function"):
            jtype = "explode"
        elif method == "ASOF":
            jtype = "asof"
        elif side in ("LEFT", "RIGHT", "FULL"):
            jtype = side.lower()
        elif not explicit_inner:
            jtype = "cross"
            where = sel.args.get("where")
            if where is not None:
                # comma / CROSS joins: the join predicate usually lives in WHERE
                saved = scope.props
                for c in _conjuncts(where.this):
                    refs = {norm(col.table) for col in _columns(c) if col.table}
                    if right.alias in refs and refs <= set(scope.sources):
                        where_facts += self._facts(scope, c)
                scope.props = saved

        # ``WHERE r.rn = 1`` in this query, on a ROW_NUMBER column of the joined relation, is
        # read as if written inside it: the filter commutes with the join (inner and left joins
        # only, with no RIGHT/FULL join after it), and on a LEFT JOIN it rejects the unmatched
        # rows, which makes it an inner join
        pushed = self._pushed_dedup(scope, sel, j, right) if jtype in ("inner", "left") else []
        written = jtype
        if pushed:
            jtype = "inner"
            # the filter holds for every row of the right side that reaches the output: its conditional
            # facts (the key behind a dedup flag) are facts of the joined relation
            rp = self._apply(rp, pushed)

        ralias = right.alias
        l_eq: list[tuple[str, bool]] = []
        r_eq: list[tuple[str, bool]] = []
        pairs: list[tuple[str, str]] = []
        l_facts: list[_Fact] = []
        r_facts: list[_Fact] = []
        mixed = False
        range_on_right: set[str] = set()
        for f in facts + where_facts + pushed:
            if f.kind == "eq" and f.a is not None and f.b is not None:
                sa, sb = self._side(scope, f.a, ralias), self._side(scope, f.b, ralias)
                lt, rt = (f.a.term, f.b.term) if sa == "L" else (f.b.term, f.a.term)
                if {sa, sb} == {"L", "R"} and lt is not None and rt is not None:
                    l_eq.append((lt, f.null_safe))
                    r_eq.append((rt, f.null_safe))
                    pairs.append((lt, rt))
                elif sa == sb == "R":
                    r_facts.append(f)
                elif sa == sb == "L":
                    l_facts.append(f)
                else:
                    mixed = True
            elif f.kind in ("const", "is_null", "not_null") and f.a is not None:
                s = self._side(scope, f.a, ralias)
                (r_facts if s == "R" else l_facts if s == "L" else []).append(f)
                if s == "M":
                    mixed = True
            else:
                als = scope.aliases_of(f.deps)
                if ralias in als and len(als) > 1:
                    mixed = True
                    if f.range_terms:
                        for part in f.range_terms:
                            pa = scope.aliases_of(part)
                            if pa == {ralias}:
                                range_on_right |= set(part)
                elif als and ralias not in als:
                    l_facts.append(f)  # an L-only residual predicate

        r_term_fds = [
            fd
            for t in scope.term_fds
            for fd in scope.term_fds[t]
            if scope.aliases_of(scope.term_deps.get(t, ())) == {ralias}
        ]
        rp_t = self._apply(rp.with_fds(r_term_fds), r_facts)
        lp_t = self._apply(scope.props, l_facts)
        ru = _side_unique(rp_t, r_eq)
        lu = _side_unique(lp_t, l_eq)
        # a key known only by convention is the row identity of a raw table (transaction and log
        # index).  A join on part of it (the transaction alone) repeats rows; a join on other
        # columns (a pool address) is a lookup the convention says nothing about: unknown
        if ru is False and _only_conventional(rp_t, r_eq):
            ru = None
        if lu is False and _only_conventional(lp_t, l_eq):
            lu = None
        # what the uniqueness of each side rests on: a key that survives because the *other*
        # side is unique depends on those facts too
        rb = _side_basis(rp_t, r_eq) if ru is True else frozenset()
        lb = _side_basis(lp_t, l_eq) if lu is True else frozenset()
        ranged = None
        if ru is not True and jtype in ("inner", "left", "right", "full"):
            conds = _conjuncts(on_expr) + _conjuncts(mc)
            ranged = self._range_match(scope, conds, ralias, rp_t, r_eq)
            if ranged is not None:
                ru = True
                pinned = rp_t.closure([t for t, _ in r_eq], assume_nn=[t for t, ns in r_eq if not ns])
                rb = ranged[0].basis | pinned.explain(ranged[0].part)
        # ...or the equalities leave the partition open (a calendar joined to every entity's ranges):
        # then each left row matches at most one row per partition
        per_part = None
        if ru is not True and ranged is None and jtype in ("inner", "left") and rp_t.ranges:
            per_part = self._range_match(scope, _conjuncts(on_expr) + _conjuncts(mc), ralias, rp_t, r_eq, False)
        on_facts = facts

        l_wild = [f"{a}.*" for a in left_aliases]
        r_wild = [f"{ralias}.*"]
        strict_l_terms = {t for t, ns in l_eq if not ns}
        strict_r_terms = {t for t, ns in r_eq if not ns}
        base = scope.props  # lp plus term FDs registered while reading the ON clause

        if jtype in ("inner", "cross"):
            p = _product(base, rp, l_wild, r_wild)
            p = self._apply(p, on_facts)
            if ranged is not None:
                # the partition (through the equalities) and the value pick the one matching range row
                p = p.with_fds([FD(frozenset(a for a, _ in pairs) | {ranged[1]}, frozenset(r_wild), basis=rb)])
            p = _reduce(p)
        elif jtype == "explode":
            p = (
                _product(base, rp, l_wild, r_wild)
                if self._same_for_every_row(j.this, lp)
                else _per_row(base, rp, l_wild)
            )
            if side == "LEFT":
                p = replace(
                    p,
                    notnull=p.notnull - _cols_of(rp, ralias),
                    consts={k: v for k, v in p.consts.items() if not k.startswith(ralias + ".")},
                )
            else:
                p = self._apply(p, on_facts)
            ru = True if rp.single_row else (False if rp.keys else None)
            lu = None
        elif jtype == "asof":
            p = _outer(base, rp, l_wild, r_wild, True, None, strict_r_terms, pairs, pure=False)
            ru = True
        elif jtype == "left":
            pure = not l_facts and not mixed
            p = _outer(base, rp, l_wild, r_wild, ru, lu, strict_r_terms, pairs, pure, rb, lb)
        elif jtype == "right":
            pure = not r_facts and not mixed
            swapped = [(b, a) for a, b in pairs]
            p = _outer(rp, base, r_wild, l_wild, lu, ru, strict_l_terms, swapped, pure, lb, rb)
        else:  # full
            # the merged key needs each *whole* side unique on the join terms, not just its matching rows
            both = _side_unique(rp.with_fds(r_term_fds), r_eq) is True and _side_unique(scope.props, l_eq) is True
            p = _full(base, rp, l_wild, r_wild, ru, lu, pairs, scope, both and not mixed, rb, lb)

        if per_part is not None:
            # T-LEAD-PART: two rows of the result with the same left row and the same partition hold
            # the one range of that partition that contains v; an unmatched left row appears once
            rng = per_part[0]
            extra = [Key(k.cols | rng.part, k.strict, k.basis | rng.basis) for k in lp.keys if ALL not in k.cols]
            p = p.with_keys(extra[:4])
            if jtype == "inner":
                p = _reduce(p)

        for name in using:
            l_term, r_term = using_left[name], f"{ralias}.{name}"
            if jtype == "full":
                scope.merged[name] = f"(COALESCE({l_term}, {r_term}))"
            elif jtype == "right":
                scope.merged[name] = r_term
            else:
                scope.merged[name] = l_term
            scope.hidden.add(r_term if jtype != "right" else l_term)

        # a RIGHT JOIN is read from its preserved (right) side
        card = (
            _cardinality(jtype, lu, ru, bool(pairs)) if jtype == "right" else _cardinality(jtype, ru, lu, bool(pairs))
        )
        # equi-join plus a range predicate on the right side: an as-of / SCD2 lookup.
        if (
            card in ("one_to_many", "many_to_many", "unknown")
            and mixed
            and range_on_right
            and pairs
            and any(k.cols <= ({t for t, _ in r_eq} | range_on_right) for k in rp_t.keys if k.cols)
        ):
            card = "range"
        scope.props = p
        jinfo = self._join_info(scope, j, sinfo, jtype, card, left_aliases, right, pairs, lu, ru, lp_t, rp_t)
        cross = jinfo.cardinality == "cross"
        jinfo.repeated_keys = (lp_t.keys if ru is False or cross else ()) + (rp_t.keys if lu is False or cross else ())
        jinfo.joined_keys = p.keys
        if ranged is not None:
            rng, v = ranged
            per = f" per ({', '.join(_show(t) for t in sorted(rng.part))})" if rng.part else ""
            why = (f"the LEAD validity ranges [{_show(rng.lo)}, {_show(rng.hi)}){per} do not overlap, so "
                   f"{_show(v)} falls into at most one of them")  # fmt: skip
            if card == "many_to_one" and jtype != "right":
                jinfo.message = (
                    f"many-to-one join: {jinfo.right} is unique for each left row: {why}; the left grain is preserved"
                )
            else:
                jinfo.message += f" ({ralias}: {why})"
        if per_part is not None and lp.keys:
            rng, v = per_part
            jinfo.message += (
                f" (the LEAD validity ranges [{_show(rng.lo)}, {_show(rng.hi)}) do not overlap within one "
                f"({', '.join(_show(t) for t in sorted(rng.part))}), so {_show(v)} falls into at most one of them "
                "for each: a left row is repeated once per such group, not more)"
            )
        if card == "one_to_many" and jtype in ("inner", "left") and not pairs and lp.single_row:
            # one row (a total, a parameter) attached to every row of the other side with ON TRUE or a
            # residual predicate: the result has that side's rows, each at most once
            jinfo.severity = "info"
            jinfo.message = (f"the left side ({jinfo.left}) is a single-row relation, attached to every row of "
                            f"{ralias}; the grain of {ralias} is preserved")  # fmt: skip
            for alias in [alias for alias, x in scope.multiplied.items() if x is jinfo]:
                del scope.multiplied[alias]
        if pushed:
            jinfo.kind = written
            shown = " AND ".join(f"{_show(f.a.term)} = {f.value}" for f in pushed if f.a and f.a.term)
            jinfo.message += f" (with WHERE {shown} applied to {ralias})"
            if written == "left":
                jinfo.message += "; that filter removes the unmatched rows, so this LEFT JOIN acts as an inner join"
        sinfo.joins.append(jinfo)

    def _pushed_dedup(self, scope: _Scope, sel: exp.Select, j: exp.Join, right: _Source) -> list[_Fact]:
        """Top-level ``WHERE`` conjuncts ``r.rn = <v>`` / ``r.rn <= 1`` on a dedup column of the joined ``r``.

        A dedup column is a ROW_NUMBER that is part of a key of ``r``, or the term of a
        conditional key of ``r`` (``COUNT(*) OVER (...) = 1``).  Only conjuncts that read
        nothing but ``r`` count; an unqualified column only at the last join, when every
        relation it could belong to is in scope.
        """
        where = sel.args.get("where")
        if where is None:
            return []
        from_ = _arg(sel, "from")
        joins = (_flatten_from(from_.this)[1] if from_ is not None else []) + list(sel.args.get("joins") or [])
        if any((x.side or "").upper() in ("RIGHT", "FULL") for x in joins):
            return []
        last = bool(joins) and joins[-1] is j
        ralias = right.alias
        rp = _prefixed(right)
        numbered = {c for k in rp.keys if "ROW_NUMBER" in k.basis for c in k.cols}
        conds = {(c.term, c.value) for c in rp.conds if c.op == "="}
        out: list[_Fact] = []
        for raw in _conjuncts(where.this):
            c = _unwrap(raw)
            cols = _columns(c)
            if not cols or c.find(exp.Select) is not None:
                continue
            if not all(norm(col.table) == ralias if col.table else last for col in cols):
                continue
            value: str | None
            var, value = _at_most_one(c), "1"
            if var is None and isinstance(c, exp.EQ):
                la, lb = _literal(c.this), _literal(c.expression)
                if (la is None) != (lb is None):
                    var, value = (c.this, lb) if la is None else (c.expression, la)
            elif var is None and isinstance(c, exp.Column):
                var, value = c, "TRUE"  # WHERE r.is_latest
            elif (
                var is None and isinstance(c, exp.Is) and not c.args.get("negate") and _literal(c.expression) == "TRUE"
            ):
                var, value = c.this, "TRUE"
            if var is None or value in (None, "NULL"):
                continue
            info = self._einfo(scope, var, True)
            if not info.is_col or info.term is None or self._side(scope, info, ralias) != "R":
                continue
            if (info.term in numbered and value == "1" and (isinstance(c, exp.EQ) or _at_most_one(c) is not None)) or (
                info.term,
                value,
            ) in conds:
                out.append(_Fact("const", info, value=value))
        return out

    def _lateral_view(self, scope: _Scope, lat: exp.Expr, sinfo: SelectInfo) -> None:
        left_aliases = list(scope.sources)
        right = self._source(lat, scope) if isinstance(lat, exp.Lateral) else None
        if right is None:
            return
        lp = scope.props
        self._add_source(scope, right)
        rp = _prefixed(right)
        l_wild = [f"{a}.*" for a in left_aliases]
        if self._same_for_every_row(lat, lp):
            scope.props = _product(lp, rp, l_wild, [f"{right.alias}.*"])
        else:
            scope.props = _per_row(lp, rp, l_wild)
        ru = True if rp.single_row else (False if rp.keys else None)
        j = exp.Join(this=lat)
        sinfo.joins.append(
            self._join_info(scope, j, sinfo, "explode", "explode", left_aliases, right, [], None, ru, lp, rp)
        )

    def _same_for_every_row(self, node: exp.Expr, lp: Props) -> bool:
        """Is the row-expanding FROM item ``node`` the same relation for every left row?

        True when it reads no column at all (``UNNEST(SEQUENCE(1, 10))``), or when there is at
        most one left row.  A LATERAL subquery is taken to be correlated.
        """
        if lp.single_row:
            return True
        inner = node
        while isinstance(inner, (exp.Paren, exp.Lateral, exp.Table)) and isinstance(inner.this, exp.Expression):
            inner = inner.this
        if isinstance(inner, (exp.Subquery, exp.Select, exp.SetOperation)):
            return False
        return inner.find(exp.Column) is None

    def _side(self, scope: _Scope, info: _EInfo, right: str) -> str:
        als = scope.aliases_of(info.deps)
        if not als:
            return "N"
        if als == {right}:
            return "R"
        if right not in als:
            return "L"
        return "M"

    def _join_info(self, scope: _Scope, j: exp.Join, sinfo: SelectInfo, jtype: str, card: str, left_aliases: list[str],
                   right: _Source, pairs: list[tuple[str, str]], lu: bool | None, ru: bool | None,
                   lp: Props, rp: Props) -> JoinInfo:  # fmt: skip
        left = ", ".join(left_aliases) if left_aliases else "(none)"
        lg = format_keys(_display_keys(lp.keys))
        rg = format_keys(_display_keys(rp.keys))
        on_txt = " AND ".join(f"{_show(a)} = {_show(b)}" for a, b in pairs)
        rn = right.alias if right.alias == right.name or right.kind != "table" else f"{right.alias} ({right.name})"
        # The label describes the join from the side whose rows are kept: the left side, except
        # for a RIGHT JOIN.  "far" is the other side, the one that has to be unique for the
        # join not to repeat rows.
        if jtype == "right":
            far, far_rows, far_on = f"the left side ({left})", "left", ", ".join(_show(a) for a, _ in pairs)
            far_keys, far_grain, far_u, near_u = lp.keys, lg, lu, ru
            near, near_row = f"the grain of {right.alias}", right.alias
        else:
            far, far_rows, far_on = rn, right.alias, ", ".join(_show(b) for _, b in pairs)
            far_keys, far_grain, far_u, near_u = rp.keys, rg, ru, lu
            near, near_row = "the left grain", "left"
        no_eq = not far_on
        sev: Severity = "info"
        if card == "one_to_one":
            msg = f"one-to-one join: both sides are unique on the join key ({on_txt})"
        elif card == "many_to_one":
            msg = f"many-to-one join: {far} is unique on ({far_on}); {near} is preserved"
        elif card == "one_to_many":
            sev = "warning"
            why = f"its grain is {far_grain}" if far_keys else "its grain is unknown"
            what = "is not restricted by any equality condition" if no_eq else f"is not unique on ({far_on})"
            msg = f"fan-out join: {far} {what} ({why}); each {near_row} row can match several {far_rows} rows"
        elif card == "many_to_many":
            sev = "warning"
            what = (
                f"neither side is unique on the join key ({on_txt})" if on_txt else "the join has no equality condition"
            )
            msg = f"many-to-many fan-out join: {what}; left grain {lg}, {right.alias} grain {rg}"
        elif card == "cross":
            sev = "warning"
            msg = f"cross join with {rn}: every left row is paired with every {right.alias} row"
            if rp.single_row or lp.single_row:
                sev = "info"
                msg = f"cross join with a single-row relation ({rn if rp.single_row else left}); grain is preserved"
                card = "many_to_one" if rp.single_row else "one_to_many"
        elif card == "explode":
            msg = f"row-expanding join: {right.name} produces several rows per left row"
        elif card == "range":
            msg = f"range join on {rn}: unique only if its validity ranges do not overlap; not proven"
        elif card == "semi":
            msg = f"semi/anti join against {rn}: filters the left side without multiplying rows"
        else:
            sev = "warning"
            missing = []
            if far_u is None:
                missing.append(right.alias if jtype != "right" else "the left side")
            if near_u is None and far_u is not True:
                missing.append("the left side" if jtype != "right" else right.alias)
            who = " and ".join(missing) or right.alias
            msg = (
                f"unknown-granularity join: no known unique key for {who}, so the cardinality of joining on "
                f"({on_txt or 'no equality'}) cannot be determined"
            )
        pos = position(j) if "start" in j.meta else position(j.this)
        end = position(j.this)
        ltables = sorted(set().union(*[scope.tables.get(a, frozenset()) for a in left_aliases])) if left_aliases else []
        probe: frozenset[str] = frozenset()
        if jtype == "left":
            probe = frozenset(b for _, b in pairs) | _cols_of(rp, right.alias) & rp.notnull
        ji = JoinInfo(
            kind=jtype, cardinality=card, left=left, right=right.alias, right_name=right.name,
            on=[(_show(a), _show(b)) for a, b in pairs], left_unique=lu, right_unique=ru, left_grain=lg, right_grain=rg,
            message=msg, severity=sev, scope=sinfo.name, start=pos[0] if pos else None,
            end=(end[1] if end else (pos[1] if pos else None)), left_tables=ltables, right_tables=sorted(right.tables),
            clause_end=max((i.meta["end"] for i in j.find_all(exp.Identifier) if "end" in i.meta), default=None),
            _probe=probe,
        )  # fmt: skip
        if ru is False or card in ("cross", "explode"):
            for a in left_aliases:
                scope.multiplied.setdefault(a, ji)
        if lu is False or card == "cross":
            scope.multiplied.setdefault(right.alias, ji)
        return ji

    # ----------------------------------------------------------------- grouping
    def _group(self, scope: _Scope, sel: exp.Select, sinfo: SelectInfo | None = None) -> bool:
        """Apply GROUP BY / aggregation to ``scope``. True: the result has the rows of a SELECT DISTINCT."""
        group = sel.args.get("group")
        has_agg = any(_has_aggregate(e) for e in sel.expressions)
        for clause in ("having", "qualify"):
            c = sel.args.get(clause)
            if c is not None and clause == "having" and _has_aggregate(c):
                has_agg = True
        if group is None and not has_agg:
            return False
        if group is not None and group.args.get("all") and any(_is_star(e) for e in sel.expressions):
            # GROUP BY ALL also groups by every column a star expands to, so the rows are those of
            # SELECT DISTINCT: without an aggregate the input's facts all survive; with one, grouping
            # by columns that cannot be named here leaves only "the rows are distinct"
            if has_agg:
                # as for subtotals: an aggregate is not a function of grouping columns that cannot be named
                scope.props = Props()
                scope.grouped = True
                scope.subtotals = True
                scope.epoch += 1
                scope.group_terms = frozenset()
            return True
        terms: list[str] = []
        keyed = True
        if group is not None:
            if (
                group.args.get("rollup")
                or group.args.get("cube")
                or group.args.get("grouping_sets")
                or group.args.get("totals")
            ):
                keyed = False
            if group.args.get("all"):
                exprs = [e for e in sel.expressions if not _has_aggregate(e) and not isinstance(_unwrap(e), exp.Star)]
                exprs = [e for e in exprs if not _unwrap(e).find(exp.Window)]
            else:
                exprs = list(group.expressions)
            scope.prefer_alias = True
            for raw in exprs:
                g = _unwrap(raw)
                if isinstance(g, (exp.Rollup, exp.Cube, exp.GroupingSets)):
                    keyed = False
                    continue
                if isinstance(g, exp.Literal) and g.is_int:
                    idx = int(g.this) - 1
                    if 0 <= idx < len(sel.expressions):
                        g = _unwrap(sel.expressions[idx])
                    else:
                        continue
                elif _literal(g) is not None:
                    continue
                info = self._einfo(scope, g, True)
                if info.term is not None:
                    terms.append(info.term)
            scope.prefer_alias = False
        gset = frozenset(terms)
        self._double_counting(scope, sel, gset, sinfo)
        if not keyed:
            # ROLLUP / CUBE / GROUPING SETS add subtotal rows in which grouping columns are NULL:
            # no key, dependency, constant or NOT NULL fact of the input survives, and an
            # aggregate is not determined by the grouping columns.
            scope.props = Props()
            scope.grouped = True
            scope.subtotals = True
            scope.epoch += 1
            scope.group_terms = gset
            scope.split = group is not None and self._splits(scope, sel, group)
            return False
        old = scope.props
        wild = [f"{a}.*" for a in scope.sources]
        fds = old.fds + tuple(old.keys_as_fds(wild))
        keys = (Key(gset, True, frozenset(["GROUP BY" if gset else "aggregate"])),)
        scope.props = Props(keys, fds, old.notnull, old.consts, ())
        scope.grouped = True
        scope.epoch += 1
        scope.group_terms = gset
        scope.props = _reduce(scope.props)
        return False

    def _splits(self, scope: _Scope, sel: exp.Select, group: exp.Expr) -> bool:
        """Whether ROLLUP / CUBE / GROUPING SETS may group by one expression as if it were several columns.

        In ``SELECT b AS p, b AS q ... GROUP BY GROUPING SETS ((2), (b))`` DuckDB and PostgreSQL group by
        two columns: ``p`` is NULL in the rows of the first set, ``q`` in those of the second.  So "``b``"
        no longer stands for one value per row, and no fact about it can be trusted.  Nor can one about
        ``b + 1`` when it is grouped by next to ``b``: it may be the grouping column or computed from ``b``.
        """
        items = sel.expressions
        starred = any(_is_star(e) for e in items)
        aliases: dict[str, int] = {}
        for i, e in enumerate(items):
            if isinstance(e, exp.Alias):
                aliases.setdefault(norm(e.alias), i)
        ways: dict[str, tuple[str, int]] = {}  # term -> how the grouping names it
        reads: dict[str, frozenset[str]] = {}  # term -> the input columns it reads
        stack = list(group.expressions)
        for kind in ("grouping_sets", "rollup", "cube"):
            nested = group.args.get(kind)
            stack += nested if isinstance(nested, list) else []
        issues = len(self._an.issues)
        scope.prefer_alias = True
        try:
            while stack:
                g = _unwrap(stack.pop())
                if isinstance(g, (exp.Rollup, exp.Cube, exp.GroupingSets, exp.Tuple)):
                    stack += g.expressions
                    continue
                way = ("itself", 0)
                if isinstance(g, exp.Literal) and g.is_int:
                    if starred:
                        return True  # positions count the columns the star expands to
                    idx = int(g.this) - 1
                    if not 0 <= idx < len(items):
                        continue
                    g, way = _unwrap(items[idx]), ("position", idx)
                elif isinstance(g, exp.Column) and not g.table and norm(g.name) in aliases:
                    idx = aliases[norm(g.name)]
                    item = _unwrap(items[idx])
                    if not (isinstance(item, exp.Column) and norm(item.name) == norm(g.name)):  # not ``t.b AS b``
                        way = ("alias", idx)
                        if item.find(exp.Query):
                            g = item
                # only the names of terms and columns: evaluating the expression would analyse its subqueries again
                term = self._canon(scope, g)
                cols: set[str] = set()
                for c in g.find_all(exp.Column):
                    info = self._column(scope, c)
                    cols |= info.deps | scope.columns_of(info.deps)
                if not cols:
                    return True  # a constant that is NULL in the subtotal rows
                if ways.setdefault(term, way) != way:
                    return True
                for other, theirs in reads.items():
                    # YEAR(d) next to MONTH(d) is fine: neither can be computed from the other
                    if other != term and cols & theirs and (
                        scope.full_terms or _bare(other) in term or _bare(term) in other
                    ):  # fmt: skip
                        return True
                reads[term] = frozenset(cols)
            return False
        finally:
            scope.prefer_alias = False
            del self._an.issues[issues:]

    def _double_counting(
        self, scope: _Scope, sel: exp.Select, group: frozenset[str], sinfo: SelectInfo | None = None
    ) -> None:
        """SUM/AVG/COUNT over columns of a relation whose rows a fan-out join repeats *within a group*.

        Rows of ``a`` (key K) appear at most once per group iff K ∪ G is a key of the joined
        relation, G being the grouping terms.  So ``orders JOIN items GROUP BY customer`` double
        counts ``SUM(orders.amount)`` and ``COUNT(orders.order_id)``, while a date-spine join
        grouped by the spine's date does not.  ``COUNT(*)`` counts the joined rows, which is what
        it says; ``MIN``, ``MAX`` and anything ``DISTINCT`` do not care about repetition.

        A fan-out join is *absorbed* by the GROUP BY when no such aggregate reads a side whose
        rows it repeats (whether or not a row can appear twice in one group: summed into two
        groups it is counted twice all the same).  ``orders JOIN items GROUP BY order_id`` with
        ``SUM(items.qty)`` is the point of the join.  It is reported as information, not as a warning.
        """
        if not scope.multiplied:
            return
        roots = list(sel.expressions)
        having = sel.args.get("having")
        if having is not None:
            roots.append(having.this)
        stop = (exp.Select, exp.SetOperation, exp.Window, exp.Subquery)
        read: set[int] = set()  # joins whose repeated side some additive aggregate reads
        for root in roots:
            for n in root.walk(prune=lambda n: isinstance(n, stop)):
                if not _additive(n):
                    continue
                arg = n.this if n.this is not None else n
                aliases = scope.aliases_of(self._einfo(scope, arg).deps)
                unsafe = []
                for alias in sorted(aliases):
                    ji = scope.multiplied.get(alias)
                    src = scope.sources.get(alias)
                    if ji is None or src is None:
                        continue
                    read.add(id(ji))
                    keys = _prefixed(src).keys
                    if keys and any(not k.cols or scope.props.key_status(k.cols | group) for k in keys):
                        continue  # each row provably appears once per group
                    if keys or src.kind == "unnest":
                        # the elements of an array have no key to group by (without WITH OFFSET), but they
                        # are rows all the same: once repeated, each is aggregated once per repetition
                        unsafe.append((alias, ji))
                if len(aliases) != 1 or not unsafe:
                    continue  # grain unknown, or an expression over several relations: not claimed
                alias, ji = unsafe[0]
                self._locate(ji)
                other = ji.right if alias != ji.right else ji.left
                where = f" (line {ji.line})" if ji.line else ""
                self._issue(
                    "fanout-aggregate",
                    f"{n.sql(dialect=self.dialect, unsupported_level=ErrorLevel.IGNORE)} double counts: rows of {alias} "
                    f"are repeated by the {CARD_LABEL.get(ji.cardinality, ji.cardinality)} join with {other}{where}, "
                    f"so values of {alias} can be aggregated several times within one group",
                    n,
                    "warning",
                )
        if sinfo is None or (sel.args.get("group") is None and not group):
            return
        for ji in sinfo.joins:
            if not ji.fans_out or id(ji) in read:
                continue
            ji.severity = "info"
            ji.absorbed = True
            ji.message += (
                "; absorbed by this SELECT's GROUP BY: no SUM, AVG or COUNT reads a side whose rows it repeats"
            )

    # --------------------------------------------------------------- projection
    def _project(self, scope: _Scope, sel: exp.Select, distinct: bool) -> RelType:
        outs: list[tuple[str, str]] = []  # (output name, term)
        open_ = False
        seen: set[str] = set()

        def emit(name: str, term: str) -> None:
            if name in seen:
                return
            seen.add(name)
            outs.append((name, term))

        if any(s.open for s in scope.sources.values()):
            # ``SELECT *, ROW_NUMBER() OVER (PARTITION BY k ...)`` over a table whose columns are not
            # known: naming k shows that the table has it, so the star stands for it too.  Read the
            # other expressions first, or a key over k would be lost for want of an output column
            for e in sel.expressions:
                inner = _unwrap(e)
                if not isinstance(inner, exp.Star) and not (
                    isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star)
                ):
                    self._term(scope, e)
        for i, e in enumerate(sel.expressions):
            inner = _unwrap(e)
            star = inner if isinstance(inner, exp.Star) else None
            qual = None
            if isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star):
                star, qual = inner.this, norm(inner.table)
            if star is not None:
                if scope.grouped:
                    self._issue("star-in-aggregate", "SELECT * in an aggregate query", e)
                excl = {norm(x.name) for x in (star.args.get("except") or star.args.get("except_") or [])}
                repl = {norm(x.alias): x.this for x in (star.args.get("replace") or [])}
                ren = {}
                for x in star.args.get("rename") or []:
                    ren[norm(x.this.name)] = norm(x.alias)
                srcs = (
                    [scope.sources[qual]] if qual in scope.sources else ([] if qual else list(scope.sources.values()))
                )
                if qual and qual not in scope.sources:
                    open_ = True
                if not qual:
                    for name, term in scope.merged.items():
                        if name not in excl and term.startswith("("):
                            emit(ren.get(name, name), term)
                for s in srcs:
                    if s.open:
                        open_ = True
                    for c in list(dict.fromkeys(list(s.rel.columns) + s.rel.all_columns() + list(s.cols))):
                        term = f"{s.alias}.{c}"
                        if c in excl or (not qual and term in scope.hidden):
                            continue
                        if c in repl:
                            emit(c, self._term(scope, repl[c]))
                        else:
                            emit(ren.get(c, c), term)
                continue
            if isinstance(e, exp.Alias):
                name = norm(e.alias)
            elif isinstance(inner, exp.Column):
                name = norm(inner.name)
            else:
                name = norm(e.output_name) if e.output_name else f"_col_{i}"
            emit(name, self._term(scope, e))

        # the same term under several names: later names become aliases of the first
        first: dict[str, str] = {}
        extra: list[FD] = []
        visible: list[str] = []
        final: list[tuple[str, str]] = []
        props = Props() if scope.split else scope.props
        for name, out_term in outs:
            term = out_term
            if scope.split:
                # every column stands for itself; it still reads the same input columns
                term = f"({term} as {name})"
                scope.term_deps[term] = frozenset([out_term])
                if out_term in scope.counts:
                    props = props.with_notnull([term])
            if term in first:
                dup = f"(={name})"
                extra += [
                    FD(frozenset([term]), frozenset([dup]), nn_rhs=True),
                    FD(frozenset([dup]), frozenset([term]), nn_rhs=True),
                ]
                if any(c.op == "null" and c.term == term for c in props.conds):
                    props = replace(props, conds=(*props.conds, Cond(dup, "null", None)))
                if term in props.notnull:
                    props = props.with_notnull([dup])
                if term in props.consts:
                    props = replace(props, consts={**props.consts, dup: props.consts[term]})
                term = dup
            else:
                first[term] = name
            visible.append(term)
            final.append((name, term))
        props = props.with_fds(extra)
        if scope.exploded:
            # rows were repeated by a set-returning function: dependencies survive, keys do not
            props = replace(props, keys=(), conds=(), ranges=())
        p = props.project(visible)
        scope.out_terms, scope.out_props = dict(final), props
        mapping = {term: name for name, term in final}
        hidden = None
        if not p.keys and not distinct:
            hidden = self._hidden(scope, props, frozenset(visible), mapping)
        p = p.rename(mapping)
        cols = tuple(name for name, _ in final)
        if distinct:
            if open_:
                p = p.with_keys([Key(frozenset([ALL]), True, frozenset(["DISTINCT"]))])
            else:
                allk = Key(frozenset(cols), True, frozenset(["DISTINCT"]))
                tmp = replace(p, keys=(*p.keys, allk))
                p = replace(p, keys=tuple(_prune(list(p.keys) + tmp.candidate_keys(list(cols)))))
        return RelType(cols, open_, p, hidden)

    def _hidden(self, scope: _Scope, props: Props, visible: frozenset[str], mapping: dict[str, str]) -> Hidden | None:
        """The row identity a SELECT list leaves out (see :class:`~grainlint.relation.Hidden`)."""
        base = next(iter(scope.sources.values()), None)
        plain = base is not None and not scope.grouped and not scope.exploded
        keys = [k for k in _prefixed(base).keys if k.cols and ALL not in k.cols] if plain and base else []
        if not keys:
            # GROUP BY, or a ROW_NUMBER over rows nothing is known about: the keys made here
            keys = [k for k in props.keys if k.cols and ALL not in k.cols]
        # Otherwise only the relation read first counts.  If its key is selected, what is unknown is
        # whether a join repeats its rows, and that is the join's finding (GL02, GL03), not this one
        if keys:
            shown = props.closure(visible).cols  # selected, or fixed by what is selected (constants, equalities)
            k = min(keys, key=lambda k: (len(k.cols - shown), not k.strict, len(k.cols), sorted(k.cols)))
            missing = sorted(k.cols - shown)
            if not missing:
                return None
            cols = sorted(k.cols)
            return Hidden(
                tuple(mapping.get(c, _show(c)) for c in cols), tuple(_show(c) for c in missing), k.strict, k.basis
            )
        if not plain or base is None:
            return None
        return base.rel.hidden  # no key here either: the rows are still those of the relation read first


# --------------------------------------------------------------------------- helpers


def _flatten_from(node: exp.Expr) -> tuple[exp.Expr, list[exp.Join]]:
    """Split a FROM item into its first relation and the joins nested on it.

    sqlglot attaches the joins of ``(a JOIN b ON ...)`` and of DuckDB's
    ``FROM a JOIN b SELECT ...`` to the table node instead of the SELECT.
    """
    joins: list[exp.Join] = []
    while True:
        joins = list(node.args.get("joins") or []) + joins
        inner = node.this if isinstance(node, (exp.Subquery, exp.Paren)) else None
        if (
            inner is not None
            and not node.alias
            and isinstance(inner, (exp.Table, exp.Subquery, exp.Paren))
            and not node.args.get("pivots")
        ):
            node = inner
            continue
        return node, joins


def _is_comma(j: exp.Join) -> bool:
    return not j.kind and not j.side and not j.method and j.args.get("on") is None and not j.args.get("using")


def _show(term: str) -> str:
    if term.startswith("(") and term.endswith(")"):
        return term[1:-1]
    return term


def _display_keys(keys: Iterable[Key]) -> list[Key]:
    return [Key(frozenset(_show(c) for c in k.cols), k.strict, k.basis) for k in keys]


def _columns(e: exp.Expr) -> list[exp.Column]:
    """Column references of ``e`` that belong to its own scope (not nested queries)."""
    if isinstance(e, exp.Column):
        return [e]
    return [c for c in e.find_all(exp.Column) if not _inside_query(c, e)]


def _inside_query(node: exp.Expr, root: exp.Expr) -> bool:
    p = node.parent
    while p is not None and p is not root:
        if isinstance(p, (exp.Select, exp.SetOperation)):
            return True
        p = p.parent
    return False


def _shadowed(col: exp.Column, root: exp.Expr, alias: str) -> bool:
    """Is ``alias`` redefined by a FROM/JOIN between ``col`` and ``root``?"""
    p = col.parent
    while p is not None:
        if isinstance(p, exp.Select):
            for t in [(_arg(p, "from") or exp.From()).args.get("this")] + [j.this for j in p.args.get("joins") or []]:
                if t is not None and norm(t.alias_or_name) == alias:
                    return True
        if p is root:
            break
        p = p.parent
    return False


def _references(node: exp.Expr, name: str) -> bool:
    return any(norm(t.name) == name and not t.args.get("db") for t in node.find_all(exp.Table))


def _has_aggregate(e: exp.Expr) -> bool:
    """Does ``e`` aggregate the rows of its own query?

    ``SUM(x) OVER (...)`` does not: the windowed function is not an
    aggregation, though its arguments, partition and ordering may contain one
    (``SUM(SUM(x)) OVER ()``).
    """
    stack = [e]
    while stack:
        n = stack.pop()
        if isinstance(n, (exp.Select, exp.SetOperation)) and n is not e:
            continue
        if isinstance(n, exp.Window):
            f = n.this
            while isinstance(f, (exp.IgnoreNulls, exp.RespectNulls, exp.Filter, exp.WithinGroup)):
                stack.extend(v for k, v in f.args.items() if k != "this" and isinstance(v, exp.Expression))
                f = f.this
            if isinstance(f, exp.Expression):
                stack.extend(f.iter_expressions())
            for k, v in n.args.items():
                if k != "this":
                    stack.extend(x for x in (v if isinstance(v, list) else [v]) if isinstance(x, exp.Expression))
            continue
        if isinstance(n, exp.AggFunc):
            return True
        stack.extend(n.iter_expressions())
    return False


def _additive(n: exp.Expr) -> bool:
    """An aggregate whose result changes when an input row is repeated: SUM, AVG, COUNT(x), COUNTIF."""
    if isinstance(n, (exp.Sum, exp.Avg)):
        return not isinstance(n.this, exp.Distinct) and n.find(exp.Distinct) is None
    if isinstance(n, exp.Count):
        arg = n.this
        return arg is not None and not isinstance(arg, (exp.Star, exp.Distinct)) and _literal(arg) is None \
            and n.find(exp.Distinct) is None  # fmt: skip
    return isinstance(n, exp.CountIf)


def _addends(n: exp.Expr, terms: bool = True) -> Iterator[exp.Expr]:
    """The values a sum of ``n`` adds up: both sides of ``a + b``, the results of a CASE (not its conditions).

    Without ``terms``, ``a + b`` is one value.
    """
    parts: list[exp.Expr | None] = []
    if terms and isinstance(n, (exp.Add, exp.Sub)):
        parts = [n.this, n.expression]
    elif isinstance(n, (exp.Paren, exp.Neg, exp.Cast, exp.Round)):
        parts = [n.this]
    elif isinstance(n, exp.Coalesce):
        parts = [n.this, *n.expressions]
    elif isinstance(n, exp.Case):
        parts = [*(i.args.get("true") for i in n.args.get("ifs") or ()), n.args.get("default")]
    elif isinstance(n, exp.If):
        parts = [n.args.get("true"), n.args.get("false")]
    elif isinstance(n, (exp.Mul, exp.Div)) and n.expression.find(exp.Column) is None:
        parts = [n.this]
    elif isinstance(n, exp.Mul) and n.this.find(exp.Column) is None:
        parts = [n.expression]
    values = [p for p in parts if p is not None]
    # ``CASE WHEN o.status = 'x' THEN 1 END`` counts what its condition reads
    if not any(p.find(exp.Column) for p in values):
        yield n
        return
    for p in values:
        yield from _addends(p, terms)


def _is_row_number(node: exp.Expr | None) -> bool:
    return isinstance(node, exp.Window) and isinstance(node.this, exp.RowNumber)


def _limit_one(limit: exp.Expr) -> bool:
    v = limit.args.get("expression") if isinstance(limit, exp.Limit) else limit.args.get("count")
    if v is None:
        v = getattr(limit, "expression", None)
    lit = _literal(v) if isinstance(v, exp.Expression) else None
    return lit in ("1", "0")


def _concat_parts(e: exp.Expr) -> list[exp.Expr]:
    if isinstance(e, exp.DPipe):
        return _concat_parts(e.this) + _concat_parts(e.expression)
    if isinstance(e, exp.Concat) and not isinstance(e, exp.ConcatWs):
        out: list[exp.Expr] = []
        for x in e.expressions:
            out += _concat_parts(x)
        return out
    if isinstance(e, exp.Paren):
        return _concat_parts(e.this)
    return [e]


def _concat_ops(e: exp.Expr) -> list[exp.Expr]:
    """The ``||`` / ``CONCAT`` nodes that :func:`_concat_parts` flattens."""
    if isinstance(e, exp.Paren):
        return _concat_ops(e.this)
    if isinstance(e, exp.DPipe):
        return [e, *_concat_ops(e.this), *_concat_ops(e.expression)]
    if isinstance(e, exp.Concat) and not isinstance(e, exp.ConcatWs):
        return [e] + [n for x in e.expressions for n in _concat_ops(x)]
    return []


def _separated(kids: Sequence[_EInfo]) -> bool:
    """Every pair of adjacent non-literal parts has a non-empty literal between them."""
    prev_real = False
    for k in kids:
        if k.const is None:
            if prev_real:
                return False
            prev_real = True
        elif k.const not in ("''", "NULL"):
            prev_real = False
    return True


def _case_null_free(e: exp.Expr, nf: Callable[[exp.Expr], bool]) -> bool:
    if isinstance(e, exp.Case):
        default = e.args.get("default")
        if default is None or not nf(default):
            return False
        return all(nf(i.args["true"]) for i in e.args.get("ifs") or [])
    if isinstance(e, exp.If):
        f = e.args.get("false")
        return f is not None and nf(f) and nf(e.args["true"])
    return False


def _mk_source(
    alias: str, rel: RelType, name: str, kind: str, tables: frozenset[str], fid: int | None = None
) -> _Source:
    return _Source(alias, rel, dict.fromkeys(rel.all_columns()), name, kind, tables, fid)


def _conventional(src: _Source, conventions: Conventions) -> _Source:
    """``src`` with the dependencies a convention pack states for every relation (``scope: any``)."""
    rel = conventions.apply(src.rel, [src.name], source=False)
    return (
        src
        if rel is src.rel
        else _Source(
            src.alias, rel, dict.fromkeys(rel.all_columns()), src.name, src.kind, src.tables, src.fid, src.literals
        )
    )


def _prefixed(src: _Source) -> Props:
    cols = src.rel.all_columns()
    m = {c: f"{src.alias}.{c}" for c in cols}
    return src.rel.props.rename(m)


def _cols_of(p: Props, alias: str) -> frozenset[str]:
    pre = alias + "."
    out: set[str] = {c for c in p.notnull if c.startswith(pre)}
    return frozenset(out)


def _rename_cols(rel: RelType, names: Sequence[str]) -> RelType:
    m = dict(zip(rel.columns, names, strict=False))
    return RelType(tuple(names), rel.open, rel.props.rename(m))


def _dedupe_fds(fds: Iterable[FD]) -> tuple[FD, ...]:
    seen: dict[tuple[Cols, Cols, bool, bool], FD] = {}
    for fd in fds:
        seen.setdefault((fd.lhs, fd.rhs, fd.lax, fd.nn_rhs), fd)
    return tuple(seen.values())


def _reduce(p: Props) -> Props:
    """Shrink each key to a minimal subset of its own columns."""
    if not p.keys:
        return p
    out: list[Key] = []
    for k in p.keys:
        if ALL in k.cols or len(k.cols) <= 0:
            out.append(k)
            continue
        cols = sorted(k.cols)
        got = p.minimize(cols, k, not k.strict, cols[::-1])
        if got is None or got == k.cols:
            out.append(k)
        else:
            cl = p.closure(got, assume_nn=() if k.strict else got)
            out.append(Key(got, k.strict, k.basis | cl.explain(k.cols)))
    return replace(p, keys=tuple(_upgrade_keys(_prune(out), p.notnull)))


def _upgrade_keys(keys: Iterable[Key], notnull: frozenset[str]) -> list[Key]:
    return _prune(Key(k.cols, k.strict or (k.cols <= notnull and ALL not in k.cols), k.basis) for k in keys)


def _conds_as_fd(p: Props, wild: Sequence[str]) -> tuple[Cond, ...]:
    out = []
    rhs = frozenset(wild)
    for c in p.conds:
        fd = c.fd
        if c.key is not None:
            fd = FD(c.key.cols, rhs, lax=not c.key.strict, basis=c.key.basis)
        out.append(Cond(c.term, c.op, c.value, None, fd))
    return tuple(out)


def _product(lp: Props, rp: Props, l_wild: Sequence[str], r_wild: Sequence[str]) -> Props:
    lk = [k for k in lp.keys if ALL not in k.cols]
    rk = [k for k in rp.keys if ALL not in k.cols]
    keys = [composite(a, b) for a in lk[:4] for b in rk[:4]]
    fds = _dedupe_fds(lp.fds + rp.fds + tuple(lp.keys_as_fds(l_wild)) + tuple(rp.keys_as_fds(r_wild)))
    consts = {**lp.consts, **rp.consts}
    conds = _conds_as_fd(lp, l_wild) + _conds_as_fd(rp, r_wild)
    return Props(tuple(_prune(keys)), fds, lp.notnull | rp.notnull, consts, conds)


def _side_unique(p: Props, eq: Sequence[tuple[str, bool]]) -> bool | None:
    """Can at most one row of this side match a given row of the other side?"""
    keys = [k for k in p.keys if ALL not in k.cols]
    if not keys:
        return None
    terms = [t for t, _ in eq]
    cl = p.closure(terms, assume_nn=[t for t, null_safe in eq if not null_safe])
    return any(cl.has_all(k.cols) and (k.strict or all(c in cl.nn for c in k.cols)) for k in keys)


def _only_conventional(p: Props, eq: Sequence[tuple[str, bool]]) -> bool:
    """Every key of this side is assumed by a convention pack, and the join columns touch none of them."""
    keys = [k for k in p.keys if ALL not in k.cols]
    if not keys or not all(any(b.startswith("convention:") for b in k.basis) for k in keys):
        return False
    joined = p.closure([t for t, _ in eq], assume_nn=[t for t, null_safe in eq if not null_safe]).cols
    return not any(k.cols & joined for k in keys)


def _side_basis(p: Props, eq: Sequence[tuple[str, bool]]) -> frozenset[str]:
    """The facts behind ``_side_unique(p, eq) is True``."""
    terms = [t for t, _ in eq]
    cl = p.closure(terms, assume_nn=[t for t, null_safe in eq if not null_safe])
    for k in p.keys:
        if ALL not in k.cols and cl.has_all(k.cols) and (k.strict or all(c in cl.nn for c in k.cols)):
            return frozenset(k.basis) | frozenset(cl.explain(k.cols))
    return frozenset()


def _anchored(fds: Iterable[FD], anchors: frozenset[str]) -> list[FD]:
    """FDs of the NULL-extended side of an outer join.

    A strict FD survives only if its determinant contains a column that is
    never NULL on a matched row; otherwise it holds only where the determinant
    is non-NULL (lax).  Constants are lost.
    """
    out = []
    for fd in fds:
        if not fd.lhs:
            continue
        if fd.lax or fd.lhs & anchors:
            out.append(fd)
        else:
            out.append(FD(fd.lhs, fd.rhs, True, fd.nn_rhs, fd.basis))
    return out


def _outer(lp: Props, rp: Props, l_wild: list[str], r_wild: list[str], ru: bool | None, lu: bool | None,
           r_terms: set[str], pairs: list[tuple[str, str]], pure: bool,
           r_basis: frozenset[str] = frozenset(), l_basis: frozenset[str] = frozenset()) -> Props:  # fmt: skip
    """LEFT JOIN: ``lp`` is preserved, ``rp`` is NULL-extended.

    ``r_basis`` / ``l_basis``: what the uniqueness of that side on the join columns rests on.
    """
    lk = [k for k in lp.keys if ALL not in k.cols]
    rk = [k for k in rp.keys if ALL not in k.cols]
    keys: list[Key] = []
    if ru is True:
        keys += [Key(k.cols, k.strict, k.basis | r_basis) for k in lk]
    else:
        keys += [composite(a, b) for a in lk[:4] for b in rk[:4]]
    if lu is True:
        keys += [Key(k.cols, False, k.basis | l_basis) for k in rk]
    anchors = rp.notnull | frozenset(r_terms)
    fds = list(lp.fds) + lp.keys_as_fds(l_wild)
    fds += _anchored(list(rp.fds) + rp.keys_as_fds(r_wild), anchors)
    lset = frozenset(a for a, _ in pairs)
    if pairs:
        if pure:
            rhs = frozenset(r_wild) if ru is True else frozenset(b for _, b in pairs)
            fds.append(FD(lset, rhs))
        for a, b in pairs:
            if b in r_terms:
                fds.append(FD(frozenset([b]), frozenset([a]), lax=True, nn_rhs=True))
    conds = _conds_as_fd(lp, l_wild)
    return Props(tuple(_prune(keys)), _dedupe_fds(fds), lp.notnull, dict(lp.consts), conds)


def _full(lp: Props, rp: Props, l_wild: list[str], r_wild: list[str], ru: bool | None, lu: bool | None,
          pairs: list[tuple[str, str]], scope: _Scope, both_unique: bool,
          r_basis: frozenset[str] = frozenset(), l_basis: frozenset[str] = frozenset()) -> Props:  # fmt: skip
    lk = [k for k in lp.keys if ALL not in k.cols]
    rk = [k for k in rp.keys if ALL not in k.cols]
    keys: list[Key] = []
    for lkey in lk[:4]:
        for rkey in rk[:4]:
            anchored = bool(lkey.cols & lp.notnull) or bool(rkey.cols & rp.notnull)
            keys.append(composite(lkey, rkey, strict_ok=anchored))
    if ru is True:
        keys += [Key(k.cols, False, k.basis | r_basis) for k in lk]
    if lu is True:
        keys += [Key(k.cols, False, k.basis | l_basis) for k in rk]
    # every row of either side can appear unmatched, so only NOT NULL columns anchor an FD
    fds = _anchored(list(lp.fds) + lp.keys_as_fds(l_wild), lp.notnull)
    fds += _anchored(list(rp.fds) + rp.keys_as_fds(r_wild), rp.notnull)
    notnull: set[str] = set()
    merged = []
    for a, b in pairs:
        # the merged column of USING (and COALESCE(l.k, r.k) written out) is a value of both sides,
        # whether or not the join is one-to-one: a later join on it has an equality condition
        m = f"(COALESCE({a}, {b}))"
        scope.full_terms.add(m)
        merged.append(m)
        scope.registered.add(m)
        scope.term_deps[m] = frozenset([a, b])
        fds.append(FD(frozenset([a, b]), frozenset([m])))
        if a in lp.notnull and b in rp.notnull:
            notnull.add(m)
    if pairs and both_unique:
        strict = all(m in notnull for m in merged)
        basis = frozenset().union(*[k.basis for k in lk[:1] + rk[:1]])
        keys.append(Key(frozenset(merged), strict, basis | frozenset(["FULL JOIN on both keys"])))
    return Props(tuple(_prune(keys)), _dedupe_fds(fds), frozenset(notnull), {}, ())


def _cardinality(jtype: str, ru: bool | None, lu: bool | None, has_eq: bool) -> str:
    if jtype == "explode":
        return "explode"
    if jtype == "asof":
        return "many_to_one" if lu is not True else "one_to_one"
    if jtype == "cross" and not has_eq:
        return "cross"
    if ru is True and lu is True:
        return "one_to_one"
    if ru is True:
        return "many_to_one"
    if ru is False and lu is True:
        return "one_to_many"
    if ru is False and lu is False:
        return "many_to_many"
    if ru is False:  # left grain unknown: rows are multiplied either way
        return "one_to_many"
    if not has_eq and jtype != "cross":
        return "unknown"
    return "unknown"


# ---- relations built without a scope ---------------------------------------


def _values_rel(node: exp.Values, names: Sequence[str] = ()) -> RelType:
    rows = [r.expressions if isinstance(r, exp.Tuple) else [r] for r in node.expressions]
    width = len(rows[0]) if rows else 0
    alias = node.args.get("alias")
    if not names and isinstance(alias, exp.TableAlias):
        names = [norm(c.name) for c in alias.columns]
    cols = list(names) if len(names) == width else [f"column{i + 1}" for i in range(width)]
    keys: list[Key] = []
    nn: set[str] = set()
    basis = frozenset(["VALUES"])
    if len(rows) <= 1:
        keys.append(Key(frozenset(), True, basis))
    column: dict[str, list[tuple[str, Any] | None]] = {}
    for i, c in enumerate(cols):
        lits = [_literal(r[i]) if i < len(r) else None for r in rows]
        if all(v is not None and v != "NULL" and not v.startswith("TRY_CAST(") for v in lits):
            nn.add(c)
        ks = [_const_key(v) for v in lits]
        # usable in a key: every value is a constant of one kind (NULL counts as a value of any kind)
        if all(k is not None for k in ks) and len({k[0] for k in ks if k is not None and k[0] != "null"}) <= 1:
            column[c] = ks
    if len(rows) > 1:
        single = [c for c, ks in column.items() if len(set(ks)) == len(rows)]
        keys += [Key(frozenset([c]), True, basis) for c in single]
        rest = [c for c in column if c not in single]
        if not single and len(rest) > 1:
            # no column tells the rows apart: pairs of columns, then all of them together
            def distinct(cs: Sequence[str]) -> bool:
                return len(set(zip(*[column[c] for c in cs], strict=True))) == len(rows)

            pairs = [(a, b) for i, a in enumerate(rest[:8]) for b in rest[i + 1 : 8] if distinct((a, b))]
            keys += [Key(frozenset(pair), True, basis) for pair in pairs]
            if not pairs and len(rest) > 2 and distinct(rest):
                keys.append(Key(frozenset(rest), True, basis))
    return RelType(tuple(cols), False, Props(tuple(_prune(keys)), (), frozenset(nn)))


def _explode_rel(node: exp.Expr, names: Sequence[str]) -> RelType:
    """Rows produced *per input row* by a table function."""
    fname = _func_name(node)
    if _distinct_elements(node) == "sequence" and len(names) <= 1:
        # generate_series(1, 10) AS g(n), range(...): one row per element, all different
        cols = list(names) or [fname.lower()]
        key = Key(frozenset(cols), True, frozenset(["sequence"]))
        return RelType(tuple(cols), not names, Props((key,), (), frozenset(cols) if names else frozenset()))
    if isinstance(node, exp.Explode) and len(names) == 1 and (basis := _distinct_elements(node.this)) is not None:
        # LATERAL VIEW explode(sequence(...)) s AS d
        key = Key(frozenset(names), True, frozenset([basis]))
        return RelType(tuple(names), False, Props((key,), (), frozenset(names) if basis == "sequence" else frozenset()))
    if isinstance(node, exp.Explode) or fname in ("FLATTEN", "EXPLODE"):
        cols = list(names) or ["seq", "key", "path", "index", "value", "this"]
        if {"path", "index", "key"} <= set(cols):
            b = frozenset(["FLATTEN"])
            keys = [
                Key(frozenset(["path"]), True, b),
                Key(frozenset(["index"]), False, b),
                Key(frozenset(["key"]), False, b),
            ]
            return RelType(tuple(cols), False, Props(tuple(keys)))
        return RelType(tuple(cols), False, Props())
    if isinstance(node, exp.Posexplode) or fname == "POSEXPLODE":
        cols = list(names) or ["pos", "col"]
        return RelType(
            tuple(cols),
            False,
            Props((Key(frozenset([cols[0]]), True, frozenset(["POSEXPLODE"])),), (), frozenset([cols[0]])),
        )
    return RelType(tuple(names), not names, Props())


_SEQUENCE_TYPES = tuple(
    t for t in (getattr(exp, n, None) for n in ("GenerateSeries", "ExplodingGenerateSeries", "GenerateDateArray",
                                                 "GenerateTimestampArray"))
    if t is not None
)  # fmt: skip
_SEQUENCE_NAMES = {"SEQUENCE", "GENERATE_SERIES", "GENERATE_ARRAY", "GENERATE_DATE_ARRAY", "GENERATE_TIMESTAMP_ARRAY",
                   "RANGE", "ARRAY_GENERATE_RANGE"}  # fmt: skip


def _distinct_elements(e: exp.Expr) -> str | None:
    """Why the elements of the array ``e`` are pairwise different, or ``None`` when they need not be.

    ``sequence``: an arithmetic progression (``SEQUENCE``, ``GENERATE_SERIES``, ``GENERATE_ARRAY``,
    ``GENERATE_DATE_ARRAY``, ``RANGE``, ...).  Its step is never zero (every engine rejects that),
    so the values are strictly increasing or decreasing, and none is NULL.
    ``ARRAY_DISTINCT``: duplicates were removed; one NULL element can remain.
    """
    e = _unwrap(e)
    if isinstance(e, _SEQUENCE_TYPES) or (isinstance(e, exp.Anonymous) and _func_name(e) in _SEQUENCE_NAMES):
        return "sequence"
    if isinstance(e, exp.Func) and _func_name(e) == "ARRAY_DISTINCT":
        return "ARRAY_DISTINCT"
    return None


def _per_row(lp: Props, rp: Props, l_wild: Sequence[str]) -> Props:
    """``lp`` joined to a relation that is computed *for each of its rows* (UNNEST of a column, LATERAL).

    What is known about the right side holds among the rows made from one left row: a key of it
    identifies a row only together with a key of the left side, and a dependency or a constant
    of unknown value says nothing across left rows (``WITH OFFSET`` numbers every array from 0,
    so the offset does not determine the element).  NOT NULL facts and literal constants hold
    for every row and are kept.
    """
    lk = [k for k in lp.keys if ALL not in k.cols]
    rk = [k for k in rp.keys if ALL not in k.cols and not any(c.startswith("^") for c in k.cols)]
    keys = [composite(a, b) for a in lk[:4] for b in rk[:4]]
    literal = tuple(FD(frozenset(), frozenset([c])) for c in rp.consts)
    fds = _dedupe_fds(lp.fds + tuple(lp.keys_as_fds(l_wild)) + literal)
    notnull = lp.notnull | frozenset(c for c in rp.notnull if not c.startswith("^"))
    return Props(tuple(_prune(keys)), fds, notnull, {**lp.consts, **rp.consts}, _conds_as_fd(lp, l_wild))


#: the part of a UNION ALL's row identity that is not a column
BRANCH = "<UNION ALL branch>"


def _bare(term: str) -> str:
    """The text of a term as it reads inside a larger expression."""
    return term[1:-1] if term.startswith("(") else term


def _positional(rel: RelType, cols: Sequence[str]) -> Props:
    """Re-express ``rel``'s facts under the column names ``cols`` (by position)."""
    return rel.props.rename(dict(zip(rel.columns, cols, strict=False)))


def _union_rel(rels: Sequence[RelType], distinct: bool) -> RelType:
    first = rels[0]
    width = len(first.columns)
    aligned = all(not r.open and len(r.columns) == width for r in rels)
    if not aligned:
        return RelType(
            first.columns, True, Props((Key(frozenset([ALL]), True, frozenset(["UNION"])),) if distinct else ())
        )
    cols = first.columns
    ps = [_positional(r, cols) for r in rels]
    notnull = frozenset.intersection(*[p.notnull for p in ps])
    consts = {c: v for c, v in ps[0].consts.items() if all(p.consts.get(c) == v for p in ps)}
    keys: list[Key] = []
    if len(rels) == 1:
        keys += list(ps[0].keys)
    else:
        disc = _discriminator(cols, ps)
        if disc:
            b = frozenset(["UNION ALL of disjoint branches"])
            for k in ps[0].keys:
                if ALL in k.cols:
                    continue
                sts = [st for p in ps if (st := p.key_status(k.cols)) is not None]
                if len(sts) == len(ps):
                    strict = all(s[0] == "strict" for s in sts)
                    basis = frozenset().union(*[s[1] for s in sts]) | b
                    keys.append(Key(k.cols | disc, strict, basis))
            smallest = [
                best
                for p in ps
                if (best := min((k for k in p.keys if ALL not in k.cols), key=lambda k: len(k.cols), default=None))
                is not None
            ]
            if len(smallest) == len(ps):
                allc = frozenset().union(*[k.cols for k in smallest]) | disc
                keys.append(
                    Key(allc, all(k.strict for k in smallest), frozenset().union(*[k.basis for k in smallest]) | b)
                )
    if distinct:
        keys.append(Key(frozenset(cols), True, frozenset(["UNION"])))
    fds = tuple(FD(frozenset(), frozenset([c])) for c in consts)
    out = Props(tuple(_prune(keys)), fds, notnull, consts)
    # remarks for diagnostics (see Cond): a literal NULL column of any branch, and keys that hold
    # in every branch of a UNION ALL without holding across the branches
    remarks = {(c.term, c.op, c.value): c for p in ps for c in p.conds if c.op == "null" and c.term not in notnull}
    if len(rels) > 1 and not distinct:
        for k in ps[0].keys:
            if not k.cols or ALL in k.cols or out.key_status(k.cols):
                continue
            sts = [st for p in ps if (st := p.key_status(k.cols)) is not None]
            if len(sts) == len(ps):
                key = Key(k.cols, all(s[0] == "strict" for s in sts), frozenset().union(*[s[1] for s in sts]))
                remarks[(min(k.cols), "union", str(len(rels)))] = Cond(min(k.cols), "union", str(len(rels)), key=key)
    for p in ps if len(rels) == 1 or distinct else ():
        for c in p.conds:
            if c.op == "union":
                remarks.setdefault((c.term, c.op, c.value), c)
    hidden = None
    per_branch = [c.key for c in remarks.values() if c.op == "union" and c.key is not None]
    if per_branch and not out.keys:
        # the rows are one per (key, branch), and which branch a row came from is not a column
        k = min(per_branch, key=lambda k: (len(k.cols), sorted(k.cols)))
        hidden = Hidden((*tuple(sorted(k.cols)), BRANCH), (BRANCH,), k.strict, k.basis)
    return RelType(cols, False, replace(out, conds=tuple(remarks.values())), hidden)


def _discriminator(cols: Sequence[str], ps: Sequence[Props]) -> frozenset[str]:
    """Columns whose constants tell the branches of a UNION ALL apart, or the empty set.

    A column counts when it is a non-NULL constant in every branch.  One column whose
    constants are pairwise provably different (:func:`_all_differ`) is enough; otherwise a
    pair of columns, or more, whose *tuples* of constants are: ``('uniswap', '2')``,
    ``('uniswap', '3')``, ``('sushi', '2')``.  The smallest set found is returned (columns
    in select-list order), so that the key built with it is as narrow as possible.
    """
    usable: dict[str, list[tuple[str, Any]]] = {}
    for c in cols:
        if not all(c in p.consts and c in p.notnull for p in ps):
            continue
        ks = [_const_key(p.consts[c]) for p in ps]
        if all(k is not None for k in ks) and len({k[0] for k in ks if k is not None}) == 1:
            usable[c] = [k for k in ks if k is not None]

    def apart(cs: Sequence[str]) -> bool:
        return len(set(zip(*[usable[c] for c in cs], strict=True))) == len(ps)

    names = list(usable)
    for c in names:
        if apart([c]):
            return frozenset([c])
    if len(names) < 2 or not apart(names):
        return frozenset()
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            if apart([a, b]):
                return frozenset([a, b])
    chosen = list(names)
    for c in names:  # drop what is not needed, first column first
        rest = [x for x in chosen if x != c]
        if rest and apart(rest):
            chosen = rest
    return frozenset(chosen)


def _except_intersect_rel(left: RelType, right: RelType, intersect: bool, distinct: bool) -> RelType:
    keys = list(left.props.keys)
    aligned = not left.open and not right.open and len(left.columns) == len(right.columns)
    if intersect and aligned:
        keys += list(_positional(right, left.columns).keys)
    if distinct:
        keys.append(
            Key(frozenset(left.columns) if not left.open else frozenset([ALL]), True, frozenset(["set operation"]))
        )
    p = replace(left.props, keys=tuple(_prune(keys)))
    return RelType(left.columns, left.open, p)


def _ddl_rel(schema: exp.Schema, name: str) -> RelType:
    cols: list[str] = []
    keys: list[Key] = []
    lax: list[frozenset[str]] = []
    nn: set[str] = set()
    basis = frozenset([f"declared:{norm(name.rsplit('.', maxsplit=1)[-1])}"])
    for item in schema.expressions:
        if isinstance(item, exp.ColumnDef):
            cname = norm(item.name)
            cols.append(cname)
            for c in item.args.get("constraints") or []:
                k = c.args.get("kind")
                if isinstance(k, exp.PrimaryKeyColumnConstraint):
                    keys.append(Key(frozenset([cname]), True, basis))
                    nn.add(cname)
                elif isinstance(k, exp.UniqueColumnConstraint):
                    lax.append(frozenset([cname]))
                elif isinstance(k, exp.NotNullColumnConstraint) and not k.args.get("allow_null"):
                    nn.add(cname)
        elif isinstance(item, exp.PrimaryKey):
            kc = frozenset(norm(x.name if not isinstance(x, exp.Ordered) else x.this.name) for x in item.expressions)
            keys.append(Key(kc, True, basis))
            nn |= kc
        elif isinstance(item, exp.UniqueColumnConstraint):
            inner = item.this
            names = inner.expressions if isinstance(inner, exp.Schema) else [inner]
            lax.append(frozenset(norm(x.name) for x in names if x is not None))
        elif isinstance(item, exp.Constraint):
            for sub in item.expressions:
                if isinstance(sub, exp.PrimaryKey):
                    kc = frozenset(norm(x.name) for x in sub.expressions)
                    keys.append(Key(kc, True, basis))
                    nn |= kc
                elif isinstance(sub, exp.UniqueColumnConstraint):
                    inner = sub.this
                    names = inner.expressions if isinstance(inner, exp.Schema) else [inner]
                    lax.append(frozenset(norm(x.name) for x in names if x is not None))
    keys.extend(Key(kc, kc <= nn, basis) for kc in lax if kc)
    return RelType(tuple(cols), False, Props(tuple(_prune(keys)), (), frozenset(nn)))
