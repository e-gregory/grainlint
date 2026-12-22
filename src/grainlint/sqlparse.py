"""Parsing with source positions.

sqlglot records positions on identifiers but not on ``SELECT`` or ``JOIN``
nodes.  Lints need to point at those, so we wrap each dialect's parser and
stamp ``meta["start"|"end"|"line"|"col"]`` on the nodes we care about.
"""

from __future__ import annotations

import re
from functools import cache
from typing import TYPE_CHECKING, Any

from sqlglot import TokenType, exp
from sqlglot.dialects.bigquery import BigQuery
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ParseError, TokenError

if TYPE_CHECKING:
    from sqlglot import Token
    from sqlglot.parser import Parser

__all__ = ["SqlError", "line_col", "parse", "parse_one", "position"]


class SqlError(Exception):
    """The SQL could not be parsed."""

    def __init__(self, message: str, line: int | None = None, col: int | None = None):
        super().__init__(message)
        self.line = line
        self.col = col


_TOO_DEEP = "query is nested too deeply to analyse"


def _stamp(node: exp.Expr, tok: Token | None) -> None:
    if tok is None:
        return
    meta = node.meta
    if "start" not in meta:
        meta["start"] = tok.start
        meta["end"] = tok.end


@cache
def _parser_class(base: type[Parser], aggregate_where: bool = False) -> type[Parser]:
    # one subclass per dialect's parser class, so the base is a variable
    class PositionedParser(base):  # type: ignore[misc, valid-type]  # dynamic base class
        def _parse_select(self, *args: Any, **kwargs: Any) -> exp.Expr | None:
            tok = self._curr
            node: exp.Expr | None = super()._parse_select(*args, **kwargs)
            if isinstance(node, (exp.Select, exp.SetOperation)):
                _stamp(node, tok)
            return node

        def _parse_join(self, *args: Any, **kwargs: Any) -> exp.Join | None:
            tok = self._curr
            node: exp.Join | None = super()._parse_join(*args, **kwargs)
            if isinstance(node, exp.Join):
                _stamp(node, tok)
            return node

        if aggregate_where:

            def _parse_lambda(self, *args: Any, **kwargs: Any) -> exp.Expr | None:
                node: exp.Expr | None = super()._parse_lambda(*args, **kwargs)
                if node is None or self._curr is None or self._curr.token_type != TokenType.WHERE:
                    return node
                return _aggregate_where(self, node)

    PositionedParser.__name__ = f"Positioned{base.__name__}"
    return PositionedParser


#: tokens that may follow the condition of an aggregate ``WHERE`` modifier
_AFTER_AGG_WHERE = {TokenType.R_PAREN, TokenType.ORDER_BY, TokenType.LIMIT, TokenType.HAVING}


def _aggregate_where(parser: Parser, node: exp.Expr) -> exp.Expr | None:
    """GoogleSQL's aggregate filter ``COUNT(DISTINCT x WHERE cond)``, read as ``COUNT(DISTINCT IF(cond, x, NULL))``.

    The rewrite has the same value for every aggregate that ignores NULL inputs (COUNT, SUM,
    AVG, MIN, MAX, ...) and reads the same columns, which is all the analysis needs.  sqlglot
    does not know the modifier; the parser is positioned on ``WHERE`` right after an argument.
    Anything else after the condition than the end of the call (or its ORDER BY / LIMIT) is
    left to the ordinary parse error.
    """
    index = parser._index
    parser._advance()
    parse_cond = getattr(parser, "_parse_disjunction", None) or parser._parse_conjunction
    cond = parse_cond()
    if cond is None or not parser._curr or parser._curr.token_type not in _AFTER_AGG_WHERE:
        parser._retreat(index)
        return node

    def guarded(e: exp.Expr) -> exp.Expr:
        value = exp.Literal.number(1) if isinstance(e, exp.Star) else e
        return exp.If(this=cond.copy(), true=value, false=exp.Null())

    if isinstance(node, exp.Distinct) and len(node.expressions) == 1:
        node.set("expressions", [guarded(node.expressions[0])])
    elif isinstance(node, exp.Distinct):
        parser._retreat(index)
        return node
    else:
        node = guarded(node)
    return parser._parse_limit(parser._parse_order(node))


def _dialect(dialect: str | None) -> Dialect:
    return Dialect.get_or_raise(dialect)


def parse(sql: str, dialect: str | None = None) -> list[exp.Expr]:
    d = _dialect(dialect)
    try:
        tokens = d.tokenize(sql)
        parser = _parser_class(d.parser_class, isinstance(d, BigQuery))(dialect=d)
        trees = parser.parse(tokens, sql)
    except ParseError as e:
        line = col = None
        msg = str(e).split("\n")[0]
        if e.errors:
            line, col = e.errors[0].get("line"), e.errors[0].get("col")
            desc = e.errors[0].get("description")
            if desc:
                msg = f"{_tidy(desc)} (line {line}, col {col})" if line else _tidy(desc)
        if "recursion depth" in msg.lower():
            msg = _TOO_DEEP
        raise SqlError(msg, line, col) from e
    except TokenError as e:
        raise SqlError(str(e).split("\n")[0]) from e
    except RecursionError as e:  # pathological nesting
        raise SqlError(_TOO_DEEP) from e
    out = [t for t in trees if t is not None]
    for t in out:
        _fill_positions(t)
    return out


_TOKEN_REPR = re.compile(
    r"<Token token_type: (?:<)?TokenType\.(\w+)(?:: [^>]*>)?, text: (.*?), line: \d+, col: \d+, start: \d+, end: \d+, comments: \[.*?\]>"
)


_MISSING = re.compile(r"Required keyword: '\w+' missing for <class '[\w.]+\.(\w+)'>")


def _tidy(description: str) -> str:
    """sqlglot error text with token dumps replaced by the token itself."""

    def token(m: re.Match[str]) -> str:
        return "the end of the query" if m.group(1) in ("SENTINEL", "EOF") or not m.group(2) else f"'{m.group(2)}'"

    text = _TOKEN_REPR.sub(token, description).rstrip(".")
    return _MISSING.sub(lambda m: f"incomplete {m.group(1).upper()} clause", text)


def parse_one(sql: str, dialect: str | None = None) -> exp.Expr:
    trees = parse(sql, dialect)
    if not trees:
        raise SqlError("no SQL statement found")
    return trees[-1]


def _fill_positions(tree: exp.Expr) -> None:
    """First branch of a set operation shares the set operation's start."""
    for node in tree.find_all(exp.SetOperation):
        first = node.this
        if isinstance(first, (exp.Select, exp.SetOperation)) and "start" not in first.meta and "start" in node.meta:
            first.meta.update({k: node.meta[k] for k in ("start", "end")})


def position(node: exp.Expr | None) -> tuple[int, int] | None:
    """Best-effort ``(start, end)`` character offsets of ``node`` (end inclusive).

    Uses the node's own stamp, else the span of the identifiers inside it.
    """
    if node is None:
        return None
    if "start" in node.meta:
        return node.meta["start"], node.meta["end"]
    lo: int | None = None
    hi: int | None = None
    for ident in node.find_all(exp.Identifier):
        m = ident.meta
        if "start" in m:
            lo = m["start"] if lo is None else min(lo, m["start"])
            hi = m["end"] if hi is None else max(hi, m["end"])
    if lo is None or hi is None:
        return None
    return lo, hi


def line_col(sql: str, offset: int) -> tuple[int, int]:
    """1-based line and column of a character offset."""
    line = sql.count("\n", 0, offset) + 1
    col = offset - (sql.rfind("\n", 0, offset) + 1) + 1
    return line, col
