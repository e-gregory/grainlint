"""The oracle itself: it must reject each kind of false claim, and the data
generators must produce data that satisfies the declared constraints.

Without these, a fuzz run that reports "0 unsound results" proves nothing.
"""

from __future__ import annotations

import random

import duckdb
import pytest

from grainlint import Catalog, RelType
from grainlint.props import ALL, FD, Key, Props

from ..conftest import SHOP
from ..support.fuzz import load, random_schema
from ..support.oracle import check_relation

F = frozenset


@pytest.fixture()
def con():
    c = duckdb.connect()
    c.execute("create table t (a integer, b integer, c integer)")
    c.execute("insert into t values (1, 10, 5), (2, 10, 5), (3, null, 5), (4, null, 5), (4, 20, 5)")
    yield c
    c.close()


def rel(**kw) -> RelType:
    return RelType(("a", "b", "c"), False, Props(**kw))


def kinds(con, r: RelType) -> list[str]:
    return [v.kind for v in check_relation(con, "t", r)]


def test_true_claims_pass(con):
    r = rel(
        keys=(Key(F(["a", "b"])),),
        fds=(FD(F(), F(["c"])), FD(F(["b"]), F(["c"]))),
        notnull=F(["a", "c"]),
        consts={"c": "5"},
    )
    assert kinds(con, r) == []


@pytest.mark.parametrize(
    "props, kind",
    [
        (dict(keys=(Key(F(["a"])),)), "key"),  # a = 4 twice
        (dict(keys=(Key(F(["b"]), strict=False),)), "key"),  # b = 10 twice among non-NULLs
        (dict(keys=(Key(F(["a", "c"])),)), "key"),
        (dict(keys=(Key(F()),)), "key"),  # not a single row
        (dict(keys=(Key(F(["missing"])),)), "key"),
        (dict(notnull=F(["b"])), "notnull"),
        (dict(consts={"a": "1"}), "const"),
        (dict(fds=(FD(F(["a"]), F(["b"])),)), "fd"),  # a = 4 maps to NULL and 20
        (dict(fds=(FD(F(), F(["a"])),)), "fd"),
        (
            dict(
                fds=(FD(F(["a"]), F(["c"]), nn_rhs=True), FD(F(["c"]), F(["b"]), nn_rhs=True)),
            ),
            "fd",
        ),
        (dict(fds=(FD(F(["c"]), F(["b"]), lax=True),)), "fd"),
    ],
)
def test_false_claims_are_caught(con, props, kind):
    assert kind in kinds(con, rel(**props))


def test_nn_rhs_claim_is_checked(con):
    r = rel(fds=(FD(F(["a"]), F(["c"]), nn_rhs=True),))
    assert kinds(con, r) == []
    con.execute("insert into t values (9, 1, null)")
    assert kinds(con, r) == ["fd-nn"]


def test_strict_and_lax_keys_differ_only_on_nulls(con):
    con.execute("create or replace table t (a integer, b integer, c integer)")
    con.execute("insert into t values (1, null, 0), (2, null, 0), (3, 7, 0)")
    assert kinds(con, rel(keys=(Key(F(["b"]), strict=False),))) == []
    assert kinds(con, rel(keys=(Key(F(["b"])),))) == ["key"]


def test_all_columns_key_and_duplicates(con):
    assert kinds(con, rel(keys=(Key(F([ALL])),))) == []
    con.execute("insert into t values (1, 10, 5)")
    assert kinds(con, rel(keys=(Key(F([ALL])),))) == ["key"]


def test_column_list_is_checked_unless_the_relation_is_open(con):
    assert kinds(con, RelType(("a", "b"), False, Props())) == ["columns"]
    assert kinds(con, RelType(("a", "b"), True, Props())) == []


@pytest.mark.parametrize("seed", range(40))
def test_fuzz_data_satisfies_its_declared_constraints(seed):
    rng = random.Random(seed)
    tables = random_schema(rng)
    con = duckdb.connect()
    load(con, tables, rng)
    cat = Catalog.from_dict({t.name: t.spec() for t in tables if t.declared})
    for t in tables:
        if t.declared:
            assert check_relation(con, t.name, cat.lookup(t.name)[0]) == [], t
    con.close()


def test_shop_data_satisfies_the_shop_catalog_and_is_not_trivial(shop_dbs):
    cat = Catalog.from_dict(SHOP)
    for con in shop_dbs:
        for name in SHOP:
            assert check_relation(con, name, cat.lookup(name)[0]) == []
    # the data must be able to refute plausible but undeclared keys
    refuted = 0
    for con in shop_dbs:
        for name, cols in (
            ("orders", ["customer_id"]),
            ("order_items", ["order_id"]),
            ("payments", ["order_id"]),
            ("events", ["event_id"]),
        ):
            wrong = RelType(tuple(SHOP[name]["columns"]), False, Props(keys=(Key(F(cols)),)))
            refuted += bool(check_relation(con, name, wrong))
    assert refuted >= 12
