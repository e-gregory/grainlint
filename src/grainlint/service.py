"""JSON-in / JSON-out front door for editors: the browser playground calls this from Pyodide.

One request analyses one SQL buffer against a schema, which can be given as
``CREATE TABLE`` DDL (the playground's schema pane), as a catalog dict (see
:meth:`grainlint.relation.Catalog.from_dict`), or both::

    analyze_request({"sql": "select ...", "schema": "create table orders (...);"})

``"grain"`` declares the grain the result is meant to have (``"order_id, sku"``, a list of
columns, or a list of such keys); fan-out joins are then judged against it, see
:mod:`grainlint.intent`.

Nothing here raises on bad input: errors come back in the response, because an
editor calls this on every keystroke with half-typed SQL.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from . import __version__
from .analyzer import Analyzer, Options
from .diagnostics import RULES, diagnostics, grain_text, key_explanations
from .intent import Declared, judge_fanouts, parse_grain
from .relation import Catalog

if TYPE_CHECKING:
    from collections.abc import Mapping

#: the schema pane is re-parsed only when its text changes
_schema_cache: dict[tuple[str, str, str | None], tuple[Catalog, list[dict[str, Any]], str | None]] = {}


def schema_catalog(schema: str | None, catalog: Mapping[str, Any] | None = None, dialect: str | None = None) -> tuple[Catalog, list[dict[str, Any]], str | None]:  # fmt: skip
    """Catalog from a spec dict plus the tables declared by ``CREATE TABLE`` statements in ``schema``.

    Returns ``(catalog, tables, error)`` where ``tables`` describes each DDL table.
    """
    key = (schema or "", json.dumps(catalog, sort_keys=True) if catalog else "", dialect)
    hit = _schema_cache.get(key)
    if hit is not None:
        return hit
    cat = Catalog.from_dict(catalog) if catalog else Catalog()
    tables: list[dict[str, Any]] = []
    error = None
    if schema and schema.strip():
        a = Analyzer(cat, dialect).analyze(schema, name="schema")
        error = a.error
        for name, rel in a.created.items():
            cat.add(name, rel, label=name)
            tables.append({"name": name, "grain": rel.describe(), "columns": list(rel.columns)})
    if len(_schema_cache) > 16:
        _schema_cache.clear()
    _schema_cache[key] = (cat, tables, error)
    return cat, tables, error


def analyze_request(req: Mapping[str, Any]) -> dict[str, Any]:
    """Analyse ``req["sql"]``; see the module docstring for the request shape."""
    t0 = time.perf_counter()
    sql = req.get("sql") or ""
    dialect = req.get("dialect") or None
    out: dict[str, Any] = {
        "version": __version__,
        "ok": False,
        "grain": None,
        "diagnostics": [],
        "selects": [],
        "joins": [],
    }
    try:
        cat, tables, schema_error = schema_catalog(req.get("schema"), req.get("catalog"), dialect)
    except Exception as e:  # noqa: BLE001 - a malformed catalog spec is reported, not raised
        cat, tables, schema_error = Catalog(), [], f"{type(e).__name__}: {e}"
    out["schema_tables"] = tables
    out["schema_error"] = schema_error
    if not sql.strip():
        out.update(ok=True, error=None, empty=True, ms=round((time.perf_counter() - t0) * 1000, 1))
        return out
    opts = replace(Options.strict() if req.get("strict") else Options(), timeout=float(req.get("timeout") or 10))
    try:
        a = Analyzer(cat, dialect, opts).analyze(sql, name=req.get("name") or "query")
    except Exception as e:  # noqa: BLE001 - never let an analyzer bug take the editor down
        out.update(error=f"internal error: {type(e).__name__}: {e}", ms=round((time.perf_counter() - t0) * 1000, 1))
        return out
    declared = _declared(req.get("grain"))
    judge_fanouts(a, declared)
    diags = diagnostics(a, verbose=bool(req.get("verbose", True)), subqueries=bool(req.get("subqueries", False)))
    selects = []
    for s in a.selects:
        d = s.to_dict()
        d["text"] = grain_text(s)
        d["why"] = key_explanations(s)
        d.pop("joins", None)
        selects.append(d)
    out.update(
        ok=a.error is None,
        error=a.error,
        grain=a.grain if a.error is None else None,
        known=bool(a.rel.keys),
        keys=a.rel.to_dict()["keys"],
        columns=list(a.rel.columns),
        diagnostics=[d.to_dict() for d in diags],
        declared=[{"columns": list(d.columns), "proven": a.rel.key_status(d.columns) is not None} for d in declared],
        selects=selects,
        joins=[j.to_dict() for j in a.joins],
        tables=list(a.tables),
        unknown_tables=list(a.unknown_tables),
        ms=round((time.perf_counter() - t0) * 1000, 1),
    )
    return out


def _declared(spec: Any) -> list[Declared]:
    """The ``grain`` of a request: one key as text or as a list of columns, or a list of keys."""
    if not spec:
        return []
    keys = spec if isinstance(spec, list) and all(isinstance(k, list) for k in spec) else [spec]
    out = [parse_grain(k if isinstance(k, (str, list)) else str(k), "declared grain") for k in keys]
    return [d for d in out if d is not None]


def analyze_json(request: str) -> str:
    """:func:`analyze_request` over JSON strings (what crosses the Pyodide boundary)."""
    try:
        req = json.loads(request)
    except ValueError as e:
        return json.dumps({"ok": False, "error": f"bad request: {e}", "diagnostics": [], "selects": [], "joins": []})
    return json.dumps(analyze_request(req))


def rules() -> dict[str, str]:
    return dict(RULES)
