"""Build a public dbt project on real data, so grainlint's claims can be checked on real rows.

The project is matsonj/nba-monte-carlo (MIT), pinned to one commit and fetched at test time
(``GRAINLINT_NBA_DIR`` can point at an existing checkout instead). Its seeds are real NBA and NFL
data: historical ELO ratings, schedules, results, team ratings and win totals. Two things are
changed in a scratch copy, never in the checkout:

* the ``games`` sources, which the project fills from live APIs (pbpstats.com, ESPN) with dlt
  before each run, are typed empty CSV files, so the build is the same every night; the
  season's results come from the project's own CSV seeds instead;
* the Monte Carlo simulation runs 100 scenarios instead of 10,000, so the build takes seconds.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO = "https://github.com/matsonj/nba-monte-carlo.git"
COMMIT = "181dc0b83657217508c292eea8cc990af108d9fe"
SCENARIOS = int(os.environ.get("GRAINLINT_NBA_SCENARIOS", "100"))

#: the columns of the dlt-loaded ``games`` tables, typed (an empty CSV would read as all VARCHAR)
GAMES = {
    "nba_dlt": {"game_id": "VARCHAR", "date": "DATE", "home_team_id": "VARCHAR", "away_team_id": "VARCHAR",
                "home_points": "INTEGER", "away_points": "INTEGER", "home_possessions": "INTEGER",
                "away_possessions": "INTEGER", "home_team_abbreviation": "VARCHAR",
                "away_team_abbreviation": "VARCHAR", "_dlt_load_id": "VARCHAR", "_dlt_id": "VARCHAR"},
    "nfl_dlt": {"winner_pts": "INTEGER", "loser_pts": "INTEGER", "event_id": "VARCHAR", "date": "TIMESTAMPTZ",
                "week": "INTEGER", "season_type": "INTEGER", "completed": "BOOLEAN", "neutral_site": "INTEGER",
                "home_team": "VARCHAR", "away_team": "VARCHAR", "winner": "VARCHAR", "loser": "VARCHAR",
                "_dlt_load_id": "VARCHAR", "_dlt_id": "VARCHAR"},
}  # fmt: skip

PROFILE = """\
default:
  target: dev
  outputs:
    dev:
      type: duckdb
      threads: 1
      path: "{db}"
      config_options:
        memory_limit: '1GB'
        threads: 1
"""


@dataclass
class Build:
    project: Path  # the dbt project directory (transform/)
    db: Path
    manifest: Path
    test_results: dict[str, str]  # test unique_id -> pass | fail | warn | error


def _run(
    args: list[str], cwd: Path, env: dict[str, str] | None = None, timeout: int = 900
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False)


def _checkout(dest: Path) -> Path:
    given = os.environ.get("GRAINLINT_NBA_DIR")
    if given:
        return Path(given)
    dest.mkdir(parents=True, exist_ok=True)
    steps = [
        ["git", "init", "-q"],
        ["git", "fetch", "-q", "--depth", "1", REPO, COMMIT],
        ["git", "checkout", "-q", "FETCH_HEAD"],
    ]
    for step in steps:
        p = _run(step, dest, timeout=300)
        if p.returncode != 0:
            msg = f"cannot fetch {REPO}@{COMMIT}: {p.stderr.strip()}"
            if os.environ.get("CI"):
                pytest.fail(msg)
            pytest.skip(msg)
    return dest


def _prepare(src: Path, work: Path) -> Path:
    import yaml

    for d in ("transform", "data"):
        shutil.copytree(
            src / d, work / d, ignore=shutil.ignore_patterns("target", "logs", "dbt_packages", "data_catalog")
        )
    for sub in ("raw", "prep", "simulator", "analysis"):
        (work / "data" / "data_catalog" / sub).mkdir(parents=True, exist_ok=True)
    proj = work / "transform"
    sources = proj / "models" / "_sources.yml"
    doc = yaml.safe_load(sources.read_text())
    for s in doc["sources"]:
        cols = GAMES.get(s["name"])
        if cols is None:
            continue
        csv = work / "dlt" / s["name"].replace("_dlt", "") / "games.csv"
        csv.parent.mkdir(parents=True, exist_ok=True)
        csv.write_text(",".join(f'"{c}"' for c in cols) + "\n")
        spec = ", ".join(f"'{c}': '{t}'" for c, t in cols.items())
        # a function call is used verbatim by dbt-duckdb; oldstyle formatting leaves the braces alone
        s["meta"] = {"external_location": f"(select * from read_csv('{csv}', header=true, columns={{{spec}}}))",
                     "formatter": "oldstyle"}  # fmt: skip
    sources.write_text(yaml.safe_dump(doc, sort_keys=False))
    (proj / "profiles.yml").write_text(PROFILE.format(db=work / "nba.duckdb"))
    return proj


@pytest.fixture(scope="session")
def nba(tmp_path_factory: pytest.TempPathFactory) -> Build:
    pytest.importorskip("dbt.adapters.duckdb", reason="dbt-duckdb is needed to build the real-data project")
    root = tmp_path_factory.mktemp("nba")
    proj = _prepare(_checkout(root / "src"), root / "work")
    dbt = shutil.which("dbt") or str(Path(sys.executable).parent / "dbt")
    env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false", DO_NOT_TRACK="1")
    common = ["--profiles-dir", ".", "--target-path", "target", "--vars", json.dumps({"scenarios": SCENARIOS})]

    def dbt_ok(*args: str) -> None:
        p = _run([dbt, *args], proj, env)
        assert p.returncode == 0, f"dbt {' '.join(args)} failed:\n{p.stdout[-4000:]}\n{p.stderr[-2000:]}"

    dbt_ok("deps", "--profiles-dir", ".")
    dbt_ok("run", *common)
    # `dbt test` rewrites the manifest without the models' compiled SQL: keep this one
    manifest = root / "manifest.json"
    shutil.copy(proj / "target" / "manifest.json", manifest)
    # the project's own tests are not all expected to pass on this data (one checks the live
    # games feed); their results are compared with grainlint's verdicts
    _run([dbt, "test", *common], proj, env)
    results: Any = json.loads((proj / "target" / "run_results.json").read_text())
    tests = {r["unique_id"]: r["status"] for r in results["results"]}
    return Build(proj, root / "work" / "nba.duckdb", manifest, tests)
