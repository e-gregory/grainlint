"""grainlint: static grain (unique key) inference for SQL."""

from typing import Any

from .analyzer import Analysis, Analyzer, JoinInfo, Options, SelectInfo
from .props import FD, Key, Props
from .relation import Catalog, RelType

__version__ = "0.1.0"

__all__ = [
    "FD",
    "Analysis",
    "Analyzer",
    "Catalog",
    "JoinInfo",
    "Key",
    "Options",
    "Props",
    "RelType",
    "SelectInfo",
    "__version__",
    "analyze",
]  # fmt: skip


def analyze(sql: str, catalog: "Catalog | dict[str, Any] | None" = None, dialect: str | None = None,
            options: "Options | None" = None) -> Analysis:  # fmt: skip
    """Infer the grain of ``sql``.

    ``catalog`` describes the tables the query reads: a :class:`Catalog` or a
    plain dict ``{"orders": {"columns": [...], "keys": [["order_id"]]}}``.
    """
    if isinstance(catalog, dict):
        catalog = Catalog.from_dict(catalog)
    return Analyzer(catalog, dialect, options).analyze(sql)
