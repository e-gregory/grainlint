"""Shared fixtures: the "shop" catalog used across rule tests."""

from __future__ import annotations

import os
from typing import Any

import pytest
from hypothesis import settings

from grainlint import Analyzer, Catalog

# Property tests explore at random by default, which is what finds new bugs locally.
# CI uses a fixed sequence so that a red build always means the change under test.
settings.register_profile("ci", derandomize=True, deadline=None, print_blob=True)
settings.register_profile("dev", deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))

SHOP: dict[str, dict[str, Any]] = {
    "orders": {
        "columns": ["order_id", "customer_id", "status", "amount", "created_at"],
        "primary_key": ["order_id"],
    },
    "customers": {
        "columns": ["customer_id", "name", "email", "region"],
        "primary_key": ["customer_id"],
        "unique": [["email"]],
    },
    "order_items": {
        "columns": ["order_id", "line_no", "product_id", "qty", "price"],
        "primary_key": ["order_id", "line_no"],
    },
    "products": {
        "columns": ["product_id", "sku", "category"],
        "primary_key": ["product_id"],
        "unique": [["sku"]],
        "not_null": ["sku"],
    },
    "payments": {
        "columns": ["payment_id", "order_id", "method", "amount"],
        "primary_key": ["payment_id"],
    },
    "events": {"columns": ["event_id", "user_id", "ts", "type"]},
    "daily_rates": {"columns": ["day", "currency", "rate"], "primary_key": ["day", "currency"]},
    "users_scd": {
        "columns": ["user_id", "valid_from", "valid_to", "plan"],
        "primary_key": ["user_id", "valid_from"],
    },
    # strict key that may hold one NULL
    "regions": {"columns": ["region", "manager"], "keys": [["region"]]},
}


@pytest.fixture(scope="session")
def shop() -> Catalog:
    return Catalog.from_dict(SHOP)


class Shop:
    """Callable helper: ``g("select ...")`` returns the Analysis."""

    def __init__(self, catalog: Catalog, dialect: str | None = None):
        self.catalog = catalog
        self.dialect = dialect

    def __call__(self, sql: str, dialect: str | None = None, **kw):
        return Analyzer(self.catalog, dialect or self.dialect, **kw).analyze(sql)

    def grain(self, sql: str, dialect: str | None = None, **kw) -> str:
        a = self(sql, dialect, **kw)
        assert a.error is None, a.error
        return a.grain

    def cards(self, sql: str, dialect: str | None = None) -> list[str]:
        a = self(sql, dialect)
        assert a.error is None, a.error
        return [j.cardinality for j in sorted(a.joins, key=lambda j: j.start or 0)]


@pytest.fixture(scope="session")
def g(shop) -> Shop:
    return Shop(shop)
