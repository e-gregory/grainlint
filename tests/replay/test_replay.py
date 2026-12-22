"""The replay benchmark as a test: no real bug grainlint catches today may slip, and the fixed
versions may not gain warnings. See ``bench.py`` for the verdicts and ``README.md`` for the cases.

After an intended change, ``python -m tests.replay --update`` rewrites ``expected.json``; the
scorecard is printed at the end of the pytest run.

The whole benchmark takes about 30 s on four cores and several minutes on a two-core CI runner,
and CI runs the fast tests on three Pythons. So under CI only Python 3.12 runs it whole; the
others run the *quick* subset: the default configuration, without the five cases that type a
large upstream project. ``GRAINLINT_REPLAY=full`` or ``quick`` overrides the choice.
"""

from __future__ import annotations

import os
import re
import sys

import pytest

from . import bench

CASES = bench.load_cases()
FULL = os.environ.get("GRAINLINT_REPLAY") == "full" or (
    os.environ.get("GRAINLINT_REPLAY") != "quick" and (not os.environ.get("CI") or sys.version_info[:2] == (3, 12))
)


@pytest.fixture(scope="module")
def results() -> dict[str, dict[str, bench.Result]]:
    if FULL:
        res = bench.run_all(CASES)
        bench.LAST_SCORECARD.append(bench.scorecard(res))
    else:
        quick = [c for c in CASES if c.id not in bench.HEAVY]
        res = bench.run_all(quick, ["default"])
        bench.LAST_SCORECARD.append(
            f"quick subset: {len(quick)} of {len(CASES)} cases, default configuration only "
            "(the full scorecard: python -m tests.replay)\n"
        )
    return res


@pytest.fixture(scope="module")
def expected() -> dict[str, object]:
    return bench.load_expected()


def test_cases_are_complete() -> None:
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids))
    assert sorted(ids) == sorted(os.listdir(bench.FIXTURES))
    held = [c for c in CASES if c.set == "heldout"]
    assert len(held) == 15
    assert {c.set for c in CASES} == {"tuned", "heldout"}
    for c in CASES:
        for phase in ("pre", "post"):
            path = os.path.join(c.dir, phase if c.kind == "sql" else f"{phase}.json.gz")
            assert os.path.exists(path), path
        for loc in c.locators:
            re.compile(loc.pattern)
            assert c.kind == "sql" or loc.model in c.select, (c.id, loc.model)
        assert c.locators or c.out_of_scope, c.id


def test_fixtures_stay_small() -> None:
    total = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(bench.FIXTURES) for f in fs)
    assert total < 8_000_000, total


def test_caught_bugs_stay_caught(results: dict[str, dict[str, bench.Result]], expected: dict[str, object]) -> None:
    lost = [line for line in bench.regressions(results, expected) if "->" in line and "alarms" not in line]
    assert not lost, "\n".join(lost)


def test_fixed_versions_gain_no_warnings(results: dict[str, dict[str, bench.Result]],
                                        expected: dict[str, object]) -> None:  # fmt: skip
    more = [line for line in bench.regressions(results, expected) if "post-fix alarms" in line]
    assert not more, "\n".join(more)


def test_expected_is_current(results: dict[str, dict[str, bench.Result]], expected: dict[str, object]) -> None:
    """An improvement is welcome, but has to be recorded so that it cannot be lost again unnoticed."""
    better = bench.improvements(results, expected)
    assert not better, "improved; run python -m tests.replay --update:\n" + "\n".join(better)


def _case(**kw: object) -> bench.Case:
    base: dict[str, object] = {"id": "x", "source": "s", "set": "tuned", "url": "", "bug": "", "kind": "sql",
                               "locators": [bench.Locator("m", r"^cte: t: ")]}  # fmt: skip
    base.update(kw)
    return bench.Case(**base)  # type: ignore[arg-type]


def F(code: str, text: str = "cte: t: fan-out", model: str = "m") -> bench.Finding:  # noqa: N802
    return bench.Finding(model, code, 1, text)


@pytest.mark.parametrize(
    ("pre", "post", "residual", "verdict", "alarms"),
    [
        ([F("GL02")], [], False, "caught", 0),
        ([F("GL02")], [F("GL02")], False, "partial", 1),
        ([F("GL02")], [F("GL02")], True, "caught", 0),
        ([F("GL03")], [], False, "partial", 0),
        ([F("GL02", "other: u: fan-out")], [F("GL05", "x")], False, "missed", 1),
        ([F("GL02")], [F("ERR", "parse-error")], False, "partial", 0),
        ([F("GL02", model="n")], [], False, "missed", 0),
    ],
)
def test_score(pre: list[bench.Finding], post: list[bench.Finding], residual: bool, verdict: str, alarms: int) -> None:
    v, _, a = bench.score(_case(residual_ok=residual), pre, post)
    assert (v, len(a)) == (verdict, alarms)
