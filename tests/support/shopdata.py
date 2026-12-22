"""Typed random data for the "shop" catalog of the rule tests.

The rows satisfy exactly what ``tests/conftest.py::SHOP`` declares (primary
keys, strict keys, UNIQUE columns, NOT NULL) and nothing more, so a grain
that only holds by luck is unlikely to survive a few seeds.
"""

from __future__ import annotations

import datetime as dt
import random
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import duckdb

TEXT = {
    "status": ["paid", "open", "shipped", "USD", "EUR", "a@x.io", "b@x.io"],
    "name": ["ann", "bob", "cy", "dee"],
    "email": ["a@x.io", "b@x.io", "c@x.io", "d@x.io", "e@x.io", "f@x.io", "g@x.io", "paid", "open"],
    "region": ["EU", "US", "APAC"],
    "sku": ["s1", "s2", "s3", "s4", "s5", "s6", "a@x.io", "b@x.io"],
    "category": ["x", "y", "z"],
    "method": ["card", "cash", "wire"],
    "type": ["order", "payment", "view"],
    "currency": ["USD", "EUR", "GBP", "paid", "open"],
    "plan": ["free", "pro"],
    "manager": ["m1", "m2"],
}
DATES = {"created_at", "day", "ts", "valid_from", "valid_to"}
DAY0 = dt.date(2024, 1, 1)


def sql_type(col: str) -> str:
    return "varchar" if col in TEXT else "date" if col in DATES else "integer"


def _value(col: str, rng: random.Random, domain: int):
    if col in TEXT:
        return rng.choice(TEXT[col])
    if col in DATES:
        return DAY0 + dt.timedelta(days=rng.randint(0, domain))
    return rng.randint(0, domain)


def load_shop(con: duckdb.DuckDBPyConnection, spec: dict, seed: int) -> None:
    rng = random.Random(seed)
    for name, s in spec.items():
        cols = s["columns"]
        pks = s.get("primary_key", [])
        pks = [pks] if pks and isinstance(pks[0], str) else list(pks)
        strict = pks + [list(k) for k in s.get("keys", [])]
        lax = [list(k) for k in s.get("unique", [])]
        nn = set(s.get("not_null", [])) | {c for k in pks for c in k}
        con.execute(f"create or replace table {name} ({', '.join(f'{c} {sql_type(c)}' for c in cols)})")
        domain = rng.choice([3, 5, 9])
        pnull = rng.choice([0.0, 0.2, 0.4])
        idx = {c: i for i, c in enumerate(cols)}
        seen: dict[tuple, set] = {}
        kept: list[tuple] = []
        for _ in range(rng.randint(8, 40)):
            if kept and rng.random() < 0.15:
                row = rng.choice(kept)  # an exact duplicate, where the constraints allow one
            else:
                row = tuple(None if (c not in nn and rng.random() < pnull) else _value(c, rng, domain) for c in cols)
            marks = []
            for kind, keys in (("s", strict), ("l", lax)):
                for k in keys:
                    val = tuple(row[idx[c]] for c in k)
                    if kind == "l" and any(v is None for v in val):
                        continue
                    marks.append(((kind, tuple(k)), val))
            if any(val in seen.setdefault(m, set()) for m, val in marks):
                continue
            for m, val in marks:
                seen[m].add(val)
            kept.append(row)
        if kept:
            con.executemany(f"insert into {name} values ({', '.join('?' for _ in cols)})", kept)
