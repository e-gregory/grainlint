"""grainlint's claims, held against real data.

The soundness oracle elsewhere runs grainlint's claims against random data. Here the data is
real (see ``conftest.py``) and so is the SQL: a public dbt project, built with dbt-duckdb. For
every model grainlint analyses,

* every key, NOT NULL and functional dependency it infers must hold on the table dbt built, and
  on each CTE of the model's SQL, materialised;
* every join it calls many-to-one or one-to-one, or unique on either side, must match at most one
  row per row of the other side when run on the real inputs (``tests.support.joincheck``);
* every unique test it judges already proven must pass in ``dbt test``.

Run with ``pytest tests/realdata -m realdata`` (needs dbt-duckdb and network access the first
time). CI runs it nightly.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

import duckdb
import pytest

from grainlint import RelType
from grainlint.dbt import ProjectAnalysis, analyze_manifest, load_manifest
from tests.support.joincheck import check_ctes, check_joins
from tests.support.oracle import Violation, check_relation

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .conftest import Build

pytestmark = [pytest.mark.realdata, pytest.mark.dbt, pytest.mark.slow]


@pytest.fixture(scope="module")
def pa(nba: Build) -> ProjectAnalysis:
    return analyze_manifest(load_manifest(str(nba.manifest), str(nba.project)))


@pytest.fixture(scope="module")
def con(nba: Build) -> Iterator[duckdb.DuckDBPyConnection]:
    # the project's views and sources read CSV files by paths relative to the dbt project
    here = os.getcwd()
    os.chdir(nba.project)
    c = duckdb.connect(str(nba.db))
    try:
        yield c
    finally:
        c.close()
        os.chdir(here)


def _renamed_duplicates(v: Violation, rel: RelType) -> bool:
    """DuckDB keeps a repeated output name as ``name_1``; grainlint lets the later column shadow it."""
    m = re.search(r"but result has (\[.*\])$", v.detail)
    if v.kind != "columns" or not m:
        return False
    extra = [c.strip("' ") for c in m.group(1).strip("[]").split(",") if c.strip("' ") not in rel.columns]
    stems = [re.fullmatch(r"(.+)_\d+", c) for c in extra]
    return all(m is not None and m.group(1) in rel.columns for m in stems)


def check(con: duckdb.DuckDBPyConnection, table: str, rel: RelType) -> list[Violation]:
    out = check_relation(con, table, rel)
    if out and all(_renamed_duplicates(v, rel) for v in out):
        out = check_relation(con, table, RelType(rel.columns, True, rel.props))
    return out


def test_project_is_analysed(pa: ProjectAnalysis) -> None:
    ms = pa.models()
    assert len(ms) >= 60
    # the Python models are the only ones without SQL
    assert {r.status for r in ms} == {"ok", "no-sql"}
    assert sum(1 for r in ms if r.status == "no-sql") == 4


def test_inferred_facts_hold_on_the_built_tables(pa: ProjectAnalysis, con: duckdb.DuckDBPyConnection) -> None:
    bad, keyed = [], 0
    for r in pa.models():
        if r.status != "ok":
            continue
        keyed += bool(r.known.props.keys)
        rels = [r.known] + ([r.inferred] if r.node.materialized in ("table", "view") else [])
        for rel in rels:
            bad += [f"{r.name}: {v}" for v in check(con, r.node.relation_name or r.name, rel)]
    assert not bad, "\n".join(bad)
    assert keyed >= 25, keyed


def test_cte_facts_hold(pa: ProjectAnalysis, con: duckdb.DuckDBPyConnection) -> None:
    bad, checked = [], 0
    for r in pa.models():
        if r.status != "ok" or r.analysis is None or r.sql is None:
            continue
        rels = {s.name: s.rel for s in r.analysis.selects}
        checked += sum(1 for s in r.analysis.selects if s.kind == "cte" and s.rel.props.keys)
        found = check_ctes(con, r.sql, r.analysis)
        bad += [f"{r.name}.{name}: {v}" for name, v in found if not _renamed_duplicates(v, rels[name])]
    assert not bad, "\n".join(bad)
    assert checked >= 40, checked


def test_join_claims_hold(pa: ProjectAnalysis, con: duckdb.DuckDBPyConnection) -> None:
    results = []
    for r in pa.models():
        if r.status == "ok" and r.analysis is not None and r.sql is not None:
            results += [(r.name, j) for j in check_joins(con, r.sql, r.analysis)]
    bad = [f"{name}: {j}" for name, j in results if not j.holds]
    assert not bad, "\n".join(bad)
    assert len(results) >= 80, len(results)


def test_tests_judged_proven_pass(pa: ProjectAnalysis, nba: Build) -> None:
    judged = [
        (r.name, t)
        for r in pa.models()
        for t in r.tests
        if t.test.kind == "unique" and t.verdict in ("proven", "implied")
    ]
    assert judged
    failed = [(name, t.test.columns, nba.test_results.get(t.test.unique_id)) for name, t in judged
              if nba.test_results.get(t.test.unique_id) != "pass"]  # fmt: skip
    assert not failed
