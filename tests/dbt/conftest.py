"""Fixtures for the dbt layer.

``shop`` is a real dbt project (``tests/fixtures/shop``).  The session
fixture builds it with dbt-duckdb, so tests can compare what grainlint
infers from ``manifest.json`` with the tables dbt actually produced.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "shop"


@dataclass
class ShopBuild:
    dir: Path
    db: Path
    manifest: Path  # written by `dbt build` (has compiled_code)
    parsed_manifest: Path  # written by `dbt parse` (no compiled_code)
    run_results: dict

    def results(self) -> dict[str, str]:
        return {r["unique_id"]: r["status"] for r in self.run_results["results"]}


def _dbt(cwd: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    exe = shutil.which("dbt") or str(Path(sys.executable).parent / "dbt")
    return subprocess.run(
        [exe, *args, "--profiles-dir", "."], cwd=cwd, env=env, capture_output=True, text=True, timeout=600, check=False
    )


@pytest.fixture(scope="session")
def shop_build(tmp_path_factory) -> ShopBuild:
    pytest.importorskip("dbt.adapters.duckdb", reason="dbt-duckdb is needed for the end-to-end dbt tests")
    work = tmp_path_factory.mktemp("shop")
    proj = work / "shop"
    shutil.copytree(FIXTURE, proj, ignore=shutil.ignore_patterns("target", "logs", "*.duckdb"))
    db = work / "shop.duckdb"
    env = dict(os.environ, SHOP_DUCKDB_PATH=str(db), DBT_SEND_ANONYMOUS_USAGE_STATS="false", DO_NOT_TRACK="1")

    p = _dbt(proj, env, "parse")
    assert p.returncode == 0, p.stdout[-3000:] + p.stderr[-2000:]
    parsed = work / "manifest.parse.json"
    shutil.copy(proj / "target" / "manifest.json", parsed)

    b = _dbt(proj, env, "build")
    assert b.returncode == 0, b.stdout[-4000:] + b.stderr[-2000:]
    # a second run exercises the incremental branch and adds a snapshot generation
    r = _dbt(proj, env, "build")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    rr = json.loads((proj / "target" / "run_results.json").read_text())
    return ShopBuild(proj, db, proj / "target" / "manifest.json", parsed, rr)
