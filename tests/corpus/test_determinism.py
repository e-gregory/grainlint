"""The output must not depend on Python's hash seed.

Sets of column names iterate in an order that changes with ``PYTHONHASHSEED``. If any of that
order leaks into the analysis (which FD fires first, which basis explains a key, how a join is
labelled), two runs on the same input disagree. Each case of the GitLab corpus is analysed in
subprocesses with different seeds, and the full response, basis lists included, must be equal.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

pytestmark = pytest.mark.corpus

HERE = pathlib.Path(__file__).resolve().parent / "gitlab" / "cases"

SCRIPT = """
import json, pathlib, sys
from grainlint.service import analyze_request
out = {}
for p in sorted(pathlib.Path(sys.argv[1]).glob("*.json")):
    case = json.loads(p.read_text())
    r = analyze_request({"sql": case["sql"], "catalog": case["catalog"], "dialect": case["dialect"], "timeout": 60})
    r.pop("seconds", None)
    r.pop("ms", None)
    out[p.stem] = r
print(json.dumps(out, sort_keys=True, default=str))
"""


def run(seed: str) -> dict[str, object]:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    proc = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(HERE)], env=env, capture_output=True, text=True, check=True
    )
    result: dict[str, object] = json.loads(proc.stdout)
    return result


def test_output_does_not_depend_on_the_hash_seed() -> None:
    first = run("1")
    for seed in ("2", "3"):
        other = run(seed)
        differing = sorted(name for name in first if first[name] != other.get(name))
        assert not differing, f"PYTHONHASHSEED=1 and {seed} disagree on: {differing}"


CLOSURE_SCRIPT = """
from grainlint.props import FD, Props
cols = [f"c{i}" for i in range(40)]
# every seed column alone determines "z", each with its own basis label
p = Props(fds=tuple(FD(frozenset([c]), frozenset(["z"]), basis=frozenset([c])) for c in cols))
print(sorted(p.closure(cols).explain(["z"])))
"""


def test_which_fd_explains_a_column_does_not_depend_on_the_hash_seed() -> None:
    outs = set()
    for seed in ("1", "2", "3", "4", "5"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        proc = subprocess.run(
            [sys.executable, "-c", CLOSURE_SCRIPT], env=env, capture_output=True, text=True, check=True
        )
        outs.add(proc.stdout)
    assert len(outs) == 1, outs
