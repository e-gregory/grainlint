"""Differential fuzzing against DuckDB.

Each seed builds a random schema with random declared constraints, fills it
with data satisfying exactly those constraints, generates random queries
(joins of every kind, GROUP BY, DISTINCT, windows with filters, set
operations, subqueries, CTEs) and checks every fact grainlint infers about
each result against the rows DuckDB returns.

The default run is short.  ``pytest -m slow`` runs many more seeds;
``GRAINLINT_FUZZ_SEEDS`` sets how many, ``GRAINLINT_FUZZ_START`` where to begin.
"""

from __future__ import annotations

import os

import pytest

from grainlint import Options
from tests.support.runner import run_seed

CHUNK = 25
MODES = {"default": None, "strict": Options.strict()}


def run_range(lo: int, hi: int, mode: str) -> dict:
    total = {"queries": 0, "invalid": 0, "keyed": 0, "errors": 0}
    failures: list[str] = []
    for seed in range(lo, hi):
        fails, stats = run_seed(seed, MODES[mode])
        failures += fails
        for k in total:
            total[k] += stats.get(k, 0)
    assert not failures, f"{len(failures)} failure(s) in seeds {lo}..{hi} ({mode}); first:\n" + failures[0]
    return total


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("lo", range(0, 150, CHUNK))
def test_random_queries_are_sound(lo, mode):
    total = run_range(lo, lo + CHUNK, mode)
    # the run must be exercising the analyzer, not skipping everything
    assert total["queries"] >= CHUNK * 3
    assert total["keyed"] >= total["queries"] * 0.3


def test_the_same_seed_gives_the_same_queries():
    assert run_seed(7)[1] == run_seed(7)[1]


@pytest.mark.slow
@pytest.mark.parametrize("mode", list(MODES))
def test_random_queries_are_sound_long(mode):
    start = int(os.environ.get("GRAINLINT_FUZZ_START", "1000"))
    n = int(os.environ.get("GRAINLINT_FUZZ_SEEDS", "1500"))
    run_range(start, start + n, mode)
