"""Lint-style diagnostics derived from an :class:`~grainlint.analyzer.Analysis`.

One place defines the rule codes, so the CLI, the SQLFluff plugin and the
playground all report the same things:

======  ===========================================================  ========
code    meaning                                                      severity
======  ===========================================================  ========
GL01    grain of a SELECT / CTE (annotation)                          info
GL02    fan-out join (one-to-many, many-to-many, cross)               warning; info when it is absorbed
                                                                      or matches a declared grain
GL03    unknown-granularity join                                      warning
GL04    one-to-one join                                               info
GL05    aggregate double counts rows repeated by a fan-out join       warning
GL06    range / as-of join whose uniqueness is not proven             info
GL07    the analysis could not see something (unknown column, ...)    info
GL08    a declared merge key (``unique_key``) may be NULL              warning
======  ===========================================================  ========

Many-to-one and semi/anti joins never multiply rows; they are available as
``GL00`` diagnostics when ``verbose`` is set.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .relation import RelType, display_order, format_key

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .analyzer import Analysis, Intent, JoinInfo, SelectInfo, Severity

RULES = {
    "GL00": "Join that preserves the grain (many-to-one, semi/anti)",
    "GL01": "Grain (unique key) of the query",
    "GL02": "Fan-out join",
    "GL03": "Unknown-granularity join",
    "GL04": "One-to-one join",
    "GL05": "Aggregate double counts after a fan-out join",
    "GL06": "Range join: uniqueness not proven",
    "GL07": "Analysis limitation",
    "GL08": "Declared unique key may be NULL",
}

_JOIN_CODE = {
    "one_to_many": "GL02", "many_to_many": "GL02", "cross": "GL02", "explode": "GL00", "unknown": "GL03",
    "one_to_one": "GL04", "range": "GL06", "many_to_one": "GL00", "semi": "GL00", "anti": "GL00",
}  # fmt: skip


@dataclass
class Diagnostic:
    code: str
    severity: Severity
    message: str
    line: int | None = None
    col: int | None = None
    start: int | None = None
    end: int | None = None
    #: the SelectInfo / JoinInfo / Issue this was derived from
    kind: str = ""
    scope: str = ""
    #: a fan-out join judged against a declared grain: ``matches`` (intended) or ``breaks``
    intent: Intent | None = None
    #: offset where the construct the finding is about ends (a JOIN clause with its ON condition)
    span_end: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def format(self, path: str = "<sql>") -> str:
        return f"{path}:{self.line or 0}:{self.col or 0}: {self.code} {self.message}"


def grain_text(s: SelectInfo, why: bool = True) -> str:
    """``grain: (a, b) — GROUP BY`` for one SELECT."""
    rel = s.rel
    who = f"grain of {s.name}" if s.kind == "cte" else "grain"
    if not rel.keys:
        return f"{who}: unknown (no unique key can be proven)"
    text = f"{who}: {rel.describe()}"
    if why:
        basis = _basis(rel.keys[0].basis for _ in [0]) if len(rel.keys) == 1 else _basis(k.basis for k in rel.keys)
        if basis:
            text += f"  [{basis}]"
    return text


def _basis(bases: Iterable[frozenset[str]]) -> str:
    labels: list[str] = []
    for b in bases:
        for x in sorted(b):
            if x not in labels:
                labels.append(x)
    proofs = [x for x in labels if not x.startswith("assume:")]
    assumed = [x.split(":", 1)[1] for x in labels if x.startswith("assume:")]
    out = ", ".join(proofs[:4]) + (", ..." if len(proofs) > 4 else "")
    if assumed:
        out += ("; " if out else "") + "assuming " + "/".join(assumed) + " keeps values distinct"
    return out


def key_explanations(s: SelectInfo) -> list[str]:
    return [f"{format_key(k)}: {_basis([k.basis]) or 'derived'}" for k in display_order(s.rel.keys)]


def diagnostics(a: Analysis, *, verbose: bool = False, subqueries: bool = False) -> list[Diagnostic]:
    """All diagnostics for an analysis, ordered by position."""
    out: list[Diagnostic] = []
    if a.error:
        i = a.issues[0] if a.issues else None
        return [
            Diagnostic(
                "GL07", "warning", f"not analysed: {a.error}", i.line if i else 1, i.col if i else 1, kind="error"
            )
        ]
    for s in a.selects:
        if (s.kind in ("cte", "final", "statement") or subqueries or (s.kind == "branch" and verbose)) and (
            s.line is not None
        ):
            out.append(Diagnostic("GL01", "info", grain_text(s), s.line, s.col, s.start, s.end, "grain", s.name))
        for j in s.joins:
            d = join_diagnostic(j)
            if d.code != "GL00" or verbose:
                out.append(d)
    for i in a.issues:
        if i.code == "fanout-aggregate":
            out.append(Diagnostic("GL05", "warning", i.message, i.line, i.col, i.start, None, "issue"))
        elif i.code != "parse-error":
            out.append(Diagnostic("GL07", "info", i.message, i.line, i.col, i.start, None, "issue"))
    out.sort(key=lambda d: (d.line is None, d.line or 0, d.col or 0, d.code))
    return out


def nullable_key(
    rel: RelType,
    cols: Iterable[str],
    *,
    source: str = "unique_key",
    line: int | None = None,
    col: int | None = None,
    scope: str = "",
) -> Diagnostic | None:
    """GL08 when a declared merge key (an incremental ``unique_key``, a surrogate key) may be NULL.

    ``rel`` is the grain of the query that produces the rows.  A MERGE matches keys with
    ``=``, which never holds for NULL, so a row whose key is NULL is inserted again on every
    run.  ``CONCAT(a, '-', b)`` and ``a || '-' || b`` are NULL as soon as one part is NULL in
    most warehouses, so a surrogate key built from a nullable column is such a key.
    """
    cols = list(cols)
    maybe = rel.nullable(cols)
    if not maybe:
        return None
    shown = ", ".join(cols)
    which = ", ".join(maybe)
    st = rel.key_status(cols)
    proven = " is unique only where it is non-NULL, and" if st is not None else ""
    msg = (
        f"declared {source} ({shown}){proven} may be NULL: {which} is not known to be non-NULL. A MERGE never "
        "matches a NULL key, so those rows are inserted again on every run; filter them out, or COALESCE "
        "the parts of a concatenated key"
    )
    return Diagnostic("GL08", "warning", msg, line, col, kind="declared", scope=scope)


def join_diagnostic(j: JoinInfo) -> Diagnostic:
    code = _JOIN_CODE.get(j.cardinality, "GL03")
    sev: Severity = "warning" if code in ("GL02", "GL03") and j.severity == "warning" else "info"
    return Diagnostic(code, sev, j.message, j.line, j.col, j.start, j.end, "join", j.scope, j.intent, j.clause_end)


def annotate(sql: str, a: Analysis, *, verbose: bool = False) -> str:
    """Return ``sql`` with ``-- grain: ...`` comment lines inserted above each SELECT, CTE and flagged join."""
    by_line: dict[int, list[Diagnostic]] = {}
    for d in diagnostics(a, verbose=verbose):
        by_line.setdefault(d.line or 1, []).append(d)
    out: list[str] = []
    for n, line in enumerate(sql.split("\n"), 1):
        indent = line[: len(line) - len(line.lstrip())]
        for d in by_line.get(n, []):
            mark = "" if d.severity == "info" else "!! "
            body = d.message if d.code == "GL01" else f"{d.code} {d.message}"
            out.append(f"{indent}-- {mark}{body}")
        out.append(line)
    return "\n".join(out)
