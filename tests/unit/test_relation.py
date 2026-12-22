"""Unit tests for relation types, grain formatting and the catalog."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from grainlint.props import ALL, FD, Cond, Key, Props
from grainlint.relation import Catalog, RelType, _split_name, display_order, format_key, format_keys, key_to_dict, norm

F = frozenset


def key(cols, strict=True) -> Key:
    return Key(F(cols.split()), strict)


# ----------------------------------------------------------------- formatting
@pytest.mark.parametrize(
    "k, text",
    [
        (key("a"), "(a)"),
        (key("b a"), "(a, b)"),
        (key("a", strict=False), "(a)?"),
        (key(""), "(single row)"),
        (Key(F([ALL])), "(all columns)"),
    ],
)
def test_format_key(k, text):
    assert format_key(k) == text


def test_format_keys_order_is_strict_then_shorter_then_alphabetical():
    keys = [key("z", strict=False), key("b c"), key("d"), key("a b"), key("a", strict=False)]
    assert format_keys(keys) == "(d) | (a, b) | (b, c) | (a)? | (z)?"
    assert format_keys([]) == "unknown"


@given(st.lists(st.tuples(st.frozensets(st.sampled_from("abcd"), min_size=1), st.booleans()), max_size=6).map(
    lambda xs: [Key(c, s) for c, s in xs]
), st.randoms())  # fmt: skip
def test_display_order_does_not_depend_on_input_order(keys, rnd):
    shuffled = list(keys)
    rnd.shuffle(shuffled)
    assert [format_key(k) for k in display_order(keys)] == [format_key(k) for k in display_order(shuffled)]


def test_key_to_dict():
    assert key_to_dict(Key(F(["b", "a"]), False, F(["GROUP BY"]))) == {
        "columns": ["a", "b"],
        "strict": False,
        "basis": ["GROUP BY"],
    }


@pytest.mark.parametrize(
    "raw, want", [("Order_ID", "order_id"), ('"Id"', "id"), ("`x`", "x"), ("[Col]", "col"), ("  a ", "a")]
)
def test_norm(raw, want):
    assert norm(raw) == want


# -------------------------------------------------------------------- RelType
def test_make_normalises_and_prunes():
    r = RelType.make(["ID", "Email", "x"], [["ID"], ["id", "x"]], lax_keys=[["Email"]], not_null=["ID"])
    assert r.columns == ("id", "email", "x")
    assert not r.open
    assert r.describe() == "(id) | (email)?"
    assert r.has_grain
    assert not r.single_row


def test_a_unique_column_that_is_not_null_is_a_strict_key():
    assert RelType.make(["a"], lax_keys=[["a"]], not_null=["a"]).describe() == "(a)"
    assert RelType.make(["a"], lax_keys=[["a"]]).with_notnull(["A"]).describe() == "(a)"


def test_open_defaults_to_whether_columns_are_known():
    assert RelType.make(None, [["id"]]).open
    assert not RelType.make(["id"], [["id"]]).open
    assert RelType.make(["id"], open=True).open
    u = RelType.unknown()
    assert u.open
    assert not u.has_grain
    assert u.describe() == "unknown"


def test_key_status_normalises_names():
    r = RelType.make(["id", "email"], [["id"]], lax_keys=[["email"]])
    assert r.key_status(["ID"])[0] == "strict"
    assert r.key_status(['"Email"'])[0] == "lax"
    assert r.key_status(["nope"]) is None


def test_all_columns_includes_columns_only_mentioned_by_facts():
    props = Props(
        keys=(key("k"), Key(F([ALL]))),
        fds=(FD(F(["k"]), F(["f"])), FD(F(["o.id"]), F(["o.*"]))),
        notnull=F(["n"]),
        consts={"c": "1"},
        conds=(Cond("rn", "=", "1", key=key("p")),),
    )
    r = RelType(("a",), True, props)
    assert r.all_columns() == ["a", "c", "f", "k", "n", "o.id", "p", "rn"]


def test_to_dict_and_to_spec():
    r = RelType.make(["id", "email", "name"], [["id"]], lax_keys=[["email"]], not_null=["id", "name"])
    d = r.to_dict()
    assert d["grain"] == "(id) | (email)?"
    assert d["not_null"] == ["id", "name"]
    assert [k["columns"] for k in d["keys"]] == [["id"], ["email"]]
    assert r.to_spec() == {
        "columns": ["id", "email", "name"], "open": False,
        "keys": [["id"]], "unique": [["email"]], "not_null": ["id", "name"],
    }  # fmt: skip


def test_to_spec_omits_internal_terms():
    r = RelType(("a",), False, Props(keys=(Key(F([ALL])),), notnull=F(["a", "o.x", "(a + 1)"])))
    assert r.to_spec() == {"columns": ["a"], "open": False, "not_null": ["a"]}


# -------------------------------------------------------------------- catalog
SPEC: dict[str, dict[str, Any]] = {
    "orders": {"columns": ["order_id", "customer_id"], "primary_key": ["order_id"]},
    "rates": {"columns": ["day", "ccy", "rate"], "primary_key": [["day", "ccy"]], "unique": [["rate"]]},
    "regions": {"keys": [["region"]]},
    "analytics.events": {"columns": ["id"], "unique": [["id"]], "not_null": ["id"], "open": True},
}


def test_from_dict_semantics():
    cat = Catalog.from_dict(SPEC)
    found = cat.lookup("orders")
    assert found is not None
    orders, label = found
    assert label == "orders"
    assert orders.describe() == "(order_id)"
    assert "order_id" in orders.props.notnull
    assert orders.keys[0].basis == {"declared:orders"}
    assert cat.lookup("rates")[0].describe() == "(ccy, day) | (rate)?"
    regions = cat.lookup("regions")[0]
    assert regions.describe() == "(region)"
    assert regions.open
    assert not regions.props.notnull
    events = cat.lookup("analytics.events")[0]
    assert events.describe() == "(id)"
    assert events.open


def test_lookup_prefers_the_most_specific_name_and_ignores_case_and_quotes():
    cat = Catalog()
    a, b = RelType.make(["a"], [["a"]]), RelType.make(["b"], [["b"]])
    cat.add("events", a)
    cat.add("raw.events", b, label="source.raw.events")
    assert cat.lookup("events")[0] is a
    assert cat.lookup("RAW.Events") == (b, "source.raw.events")
    assert cat.lookup('db."raw"."events"')[0] is b
    assert cat.lookup("other.events")[0] is a  # falls back to the bare table name
    assert cat.lookup(["db", "raw", "events"])[0] is b
    assert cat.lookup("missing") is None
    assert "events" in cat
    assert "missing" not in cat
    assert sorted(cat.names()) == ["events", "raw.events"]


def test_a_dot_inside_quotes_is_part_of_the_name():
    assert _split_name('a."b.c".d') == ["a", "b.c", "d"]
    assert _split_name("`p.q`.t") == ["p.q", "t"]
    assert _split_name("t") == ["t"]


def test_copy_is_independent():
    cat = Catalog.from_dict(SPEC)
    other = cat.copy()
    other.add("extra", RelType.unknown())
    assert "extra" in other
    assert "extra" not in cat


def test_to_dict_round_trips_grains():
    cat = Catalog.from_dict(SPEC)
    again = Catalog.from_dict(cat.to_dict())
    assert sorted(again.names()) == sorted(cat.names())
    for name in cat.names():
        a, b = cat.lookup(name)[0], again.lookup(name)[0]
        assert (a.columns, a.open, a.describe(), a.props.notnull) == (b.columns, b.open, b.describe(), b.props.notnull)


names = st.sampled_from(["a", "b", "c", "d", "e"])
spec_st = st.dictionaries(
    st.sampled_from(["t1", "t2", "s.t3"]),
    st.fixed_dictionaries(
        {"columns": st.just(["a", "b", "c", "d", "e"])},
        optional={
            "keys": st.lists(st.lists(names, unique=True, min_size=1, max_size=3), max_size=3),
            "unique": st.lists(st.lists(names, unique=True, min_size=1, max_size=3), max_size=3),
            "primary_key": st.lists(names, unique=True, min_size=1, max_size=2),
            "not_null": st.lists(names, unique=True),
        },
    ),
)


@given(spec_st)
def test_any_catalog_spec_round_trips_through_its_own_serialisation(spec):
    cat = Catalog.from_dict(spec)
    again = Catalog.from_dict(cat.to_dict())
    for name in cat.names():
        a, b = cat.lookup(name)[0], again.lookup(name)[0]
        assert a.describe() == b.describe()
        assert a.props.notnull == b.props.notnull
        assert [(k.cols, k.strict) for k in a.keys] == [(k.cols, k.strict) for k in b.keys]
