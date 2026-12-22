"""Print the replay benchmark's scorecard at the end of a pytest run that computed it."""

from __future__ import annotations

from typing import Any

from . import bench


def pytest_terminal_summary(terminalreporter: Any) -> None:
    for card in bench.LAST_SCORECARD:
        terminalreporter.section("replay benchmark scorecard")
        terminalreporter.write(card.split("## cases")[0])
