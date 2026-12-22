from __future__ import annotations

import pytest

duckdb = pytest.importorskip("duckdb")

from tests.conftest import SHOP  # noqa: E402 - after importorskip
from tests.support.shopdata import load_shop  # noqa: E402 - after importorskip

DATA_SEEDS = (1, 2, 3, 4)


@pytest.fixture(scope="session")
def shop_dbs():
    """A few DuckDB databases holding different random data for the shop catalog."""
    cons = []
    for seed in DATA_SEEDS:
        con = duckdb.connect()
        load_shop(con, SHOP, seed)
        cons.append(con)
    yield cons
    for con in cons:
        con.close()
