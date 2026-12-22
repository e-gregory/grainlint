"""Unit tests for the key / functional-dependency algebra (no SQL involved)."""

from __future__ import annotations

from grainlint.props import ALL, FD, Cond, Key, Props, _prune, _wild, composite, iter_basis

F = frozenset


def fd(lhs, rhs, **kw) -> FD:
    return FD(F(lhs.split()), F(rhs.split()), **kw)


def key(cols, strict=True, basis=()) -> Key:
    return Key(F(cols.split()), strict, F(basis))


# ------------------------------------------------------------------- closure
def test_closure_follows_chains_of_dependencies():
    p = Props(fds=(fd("a", "b"), fd("b", "c"), fd("c d", "e")))
    assert p.closure(["a"]).cols == {"a", "b", "c"}
    assert p.closure(["a", "d"]).cols == {"a", "b", "c", "d", "e"}
    assert p.closure(["d"]).cols == {"d"}


def test_closure_starts_from_constants():
    p = Props().with_const("region", "'EU'")
    assert p.closure(()).cols == {"region"}
    assert p.consts == {"region": "'EU'"}


def test_a_lax_dependency_needs_a_non_null_determinant():
    p = Props(fds=(fd("email", "customer_id", lax=True),))
    assert p.closure(["email"]).cols == {"email"}
    assert p.closure(["email"], assume_nn=["email"]).cols == {"email", "customer_id"}
    assert p.with_notnull(["email"]).closure(["email"]).cols == {"email", "customer_id"}


def test_a_lax_dependency_fires_once_an_earlier_one_proves_non_null():
    # a -> b where b is non-NULL whenever a is; b ~> c only for non-NULL b
    p = Props(fds=(fd("b", "c", lax=True), fd("a", "b", nn_rhs=True)), notnull=F(["a"]))
    cl = p.closure(["a"])
    assert cl.cols == {"a", "b", "c"}
    assert cl.is_nn("b")
    assert not cl.is_nn("c")


def test_a_lax_dependency_that_had_to_wait_fires_when_non_null_is_proven_later():
    # d -> b is found first (b may be NULL), so b ~> c has to wait;
    # d -> e -> b then shows b is non-NULL and the waiting dependency must fire.
    p = Props(
        fds=(fd("d", "e"), fd("d", "b"), fd("e", "b", nn_rhs=True), fd("b", "c", lax=True)),
        notnull=F(["d", "e"]),
    )
    cl = p.closure(["d"])
    assert cl.cols == {"b", "c", "d", "e"}
    assert cl.is_nn("b")
    for order in ((0, 1, 2, 3), (3, 2, 1, 0), (1, 0, 3, 2), (2, 3, 0, 1)):
        q = Props(fds=tuple(p.fds[i] for i in order), notnull=p.notnull)
        assert q.closure(["d"]).cols == {"b", "c", "d", "e"}, order


def test_non_null_is_not_inherited_through_a_nullable_determinant():
    p = Props(fds=(fd("a", "b", nn_rhs=True),))
    assert not p.closure(["a"]).is_nn("b")
    assert p.closure(["a"], assume_nn=["a"]).is_nn("b")


def test_closure_explains_which_facts_were_used():
    p = Props(
        fds=(
            fd("a", "b", basis=F(["test:m(a)"])),
            fd("b", "c", basis=F(["GROUP BY"])),
            fd("x", "y", basis=F(["unused"])),
        )
    )
    cl = p.closure(["a"])
    assert cl.explain(["c"]) == {"test:m(a)", "GROUP BY"}
    assert cl.explain(["b"]) == {"test:m(a)"}
    assert cl.explain(["a"]) == frozenset()


def test_wildcard_covers_plain_columns_of_that_alias_only():
    assert _wild("o.amount") == "o.*"
    assert _wild("amount") is None
    assert _wild("(o.amount + 1)") is None
    p = Props(fds=(fd("o.id", "o.*"), fd("o.status", "label")))
    cl = p.closure(["o.id"])
    assert cl.has("o.anything")
    assert cl.has("o.status")
    assert not cl.has("p.anything")
    # a dependency whose determinant is covered by the wildcard fires too
    assert cl.has("label")
    assert cl.explain(["o.status"]) == frozenset()


def test_closure_does_not_change_the_properties():
    p = Props(fds=(fd("a", "b"),), notnull=F(["a"]))
    before = (p.keys, p.fds, p.notnull, dict(p.consts))
    p.closure(["a"])
    p.closure(["b"], assume_nn=["b"])
    assert (p.keys, p.fds, p.notnull, dict(p.consts)) == before


# ---------------------------------------------------------------------- keys
def test_key_status_distinguishes_strict_and_lax():
    p = Props(keys=(key("id"), key("email", strict=False)))
    assert p.key_status(["id"])[0] == "strict"
    assert p.key_status(["id", "other"])[0] == "strict"
    assert p.key_status(["email"])[0] == "lax"
    assert p.key_status(["other"]) is None
    assert p.is_key(["email"])
    assert not p.is_strict_key(["email"])


def test_a_superset_of_a_key_reached_through_a_dependency_is_a_key():
    p = Props(keys=(key("order_id", basis=["declared:orders"]),), fds=(fd("code", "order_id", basis=F(["join"])),))
    st = p.key_status(["code"])
    assert st is not None
    status, basis = st
    assert status == "strict"
    assert basis == {"declared:orders", "join"}


def test_a_lax_key_reached_through_a_strict_dependency_stays_lax():
    p = Props(keys=(key("email", strict=False),), fds=(fd("code", "email"),))
    assert p.key_status(["code"]) is None  # NULL emails can repeat under distinct codes... and equal codes
    p2 = Props(keys=(key("email", strict=False),), fds=(fd("code", "email", nn_rhs=True),))
    assert p2.key_status(["code"])[0] == "lax"


def test_not_null_upgrades_a_lax_key():
    p = Props(keys=(key("email", strict=False),)).with_notnull(["email"])
    assert p.keys == (key("email"),)
    assert p.key_status(["email"])[0] == "strict"


def test_single_row():
    assert Props(keys=(key(""),)).single_row
    assert not Props(keys=(key("a"),)).single_row
    assert Props(keys=(key(""),)).key_status(["anything"])[0] == "strict"


def test_all_columns_key_is_never_matched_by_named_columns():
    p = Props(keys=(Key(F([ALL])),))
    assert p.key_status(["a", "b"]) is None
    assert p.candidate_keys(["a", "b"]) == []


# --------------------------------------------------------------------- prune
def test_prune_drops_keys_implied_by_a_smaller_key():
    assert _prune([key("a b"), key("a")]) == [key("a")]
    assert _prune([key("a b", strict=False), key("a")]) == [key("a")]
    assert _prune([key("a", strict=False), key("a b", strict=False)]) == [key("a", strict=False)]


def test_prune_keeps_a_strict_key_wider_than_a_lax_key():
    # (a)? says nothing about rows where a is NULL, so (a, b) still adds information
    assert _prune([key("a", strict=False), key("a b")]) == [key("a", strict=False), key("a b")]


def test_prune_prefers_the_strict_copy_and_drops_the_empty_lax_key():
    assert _prune([key("a", strict=False), key("a")]) == [key("a")]
    assert _prune([key("", strict=False)]) == []


def test_with_keys_and_composite():
    p = Props().with_keys([key("a b"), key("a")])
    assert p.keys == (key("a"),)
    c = composite(key("a", basis=["x"]), key("b", strict=False, basis=["y"]))
    assert c == Key(F(["a", "b"]), False, F(["x", "y"]))
    assert composite(key("a"), key("b"), strict_ok=False).strict is False
    assert sorted(iter_basis([key("a", basis=["x"]), key("b", basis=["y"])])) == ["x", "y"]


# ----------------------------------------------------------- candidate keys
def test_candidate_keys_are_minimal_and_use_visible_columns_only():
    p = Props(keys=(key("order_id"),), fds=(fd("order_code", "order_id"),))
    assert p.candidate_keys(["order_code", "amount"]) == [key("order_code")]
    assert p.candidate_keys(["order_id", "order_code"]) == [key("order_code"), key("order_id")]
    assert p.candidate_keys(["amount"]) == []


def test_candidate_keys_substitute_each_part_of_a_composite_key():
    p = Props(keys=(key("a b"),), fds=(fd("x", "a"), fd("y", "b")))
    assert p.candidate_keys(["x", "y"]) == [key("x y")]
    assert p.candidate_keys(["x", "b"]) == [key("b x")]
    assert p.candidate_keys(["x"]) == []


def test_candidate_keys_drop_constant_columns():
    p = Props(keys=(key("day currency"),)).with_const("currency", "'EUR'")
    assert p.candidate_keys(["day", "currency", "rate"]) == [key("day")]


def test_candidate_keys_keep_laxness():
    p = Props(keys=(key("email", strict=False),), fds=(fd("login", "email", lax=True, nn_rhs=True),))
    assert p.candidate_keys(["login"]) == [key("login", strict=False)]
    assert p.with_notnull(["login", "email"]).candidate_keys(["login"]) == [key("login")]


def test_candidate_keys_offer_every_equivalent_column():
    # a and d determine each other (both sides of a join equality): either one is the key
    p = Props(keys=(key("b c"),), fds=(fd("", "c"), fd("a", "b"), fd("a", "d"), fd("d", "a")))
    assert p.candidate_keys(["c", "d", "a"]) == [key("a"), key("d")]


def test_candidate_keys_are_minimal_across_base_keys():
    # (a, c)? on its own cannot lose c, but a alone is a key through (b, c)
    p = Props(keys=(key("b c"), key("a c", strict=False)), fds=(fd("", "c"), fd("a", "b")))
    assert p.candidate_keys(["a", "c"]) == [key("a")]


def test_a_narrower_lax_key_is_reported_next_to_a_strict_one():
    p = Props(keys=(key("email name"), key("email", strict=False)))
    assert p.candidate_keys(["email", "name"]) == [key("email", strict=False), key("email name")]
    # reached only through a lax dependency, although a strict key exists for the same base
    q = Props(keys=(key("a", strict=False),), fds=(fd("c", "a", lax=True, nn_rhs=True),), notnull=F(["a"]))
    assert q.candidate_keys(["a", "c"]) == [key("a"), key("c", strict=False)]


def test_candidate_keys_respect_the_limit():
    keys = tuple(key(f"k{i}") for i in range(40))
    assert len(Props(keys=keys).candidate_keys([f"k{i}" for i in range(40)], limit=5)) == 5


# ---------------------------------------------------------------- projection
def test_project_keeps_dependencies_between_visible_columns():
    p = Props(
        keys=(key("id"),), fds=(fd("id", "a b c"), fd("a", "hidden"), fd("hidden", "c")), notnull=F(["id", "hidden"])
    )
    q = p.project(["id", "a", "c"])
    assert q.keys == (key("id"),)
    assert q.notnull == {"id"}
    assert q.closure(["a"]).has("c"), "a -> hidden -> c must survive the loss of hidden"
    assert not q.closure(["c"]).has("a")
    assert all((f.lhs | f.rhs) <= {"id", "a", "c"} for f in q.fds)


def test_project_loses_a_key_whose_columns_are_gone():
    p = Props(keys=(key("id"),))
    assert p.project(["amount"]).keys == ()
    assert p.project(["amount"], all_key=True).keys == (Key(F(["amount"]), True, F(["DISTINCT"])),)


def test_project_keeps_constants_and_matching_conditions():
    c1 = Cond("rn", "=", "1", key=key("user_id"))
    c2 = Cond("gone", "=", "1", key=key("user_id"))
    p = Props(conds=(c1, c2)).with_const("k", "1").with_const("dropped", "2")
    q = p.project(["user_id", "rn", "k"])
    assert q.consts == {"k": "1"}
    assert q.conds == (c1,)
    assert q.closure(()).cols == {"k"}


# ------------------------------------------------------ conditional facts
def test_activate_applies_a_guarded_key_only_for_the_matching_filter():
    c = Cond("rn", "=", "1", key=key("user_id", basis=["ROW_NUMBER"]))
    p = Props(conds=(c,))
    assert p.activate("rn", "=", "2") is p
    assert p.activate("other", "=", "1") is p
    q = p.activate("rn", "=", "1")
    assert q.keys == (key("user_id", basis=["ROW_NUMBER"]),)
    assert q.conds == ()


def test_activate_is_null_ignores_the_value_and_can_add_a_dependency():
    c = Cond("dbt_valid_to", "is_null", None, key=key("id"), fd=fd("id", "name"))
    q = Props(conds=(c,)).activate("dbt_valid_to", "is_null", None)
    assert q.keys == (key("id"),)
    assert q.fds == (fd("id", "name"),)


def test_rename_reaches_every_part():
    c = Cond("a", "=", "1", key=key("a"), fd=fd("a", "b"))
    p = Props((key("a"),), (fd("a", "b", lax=True, nn_rhs=True),), F(["a"]), {"b": "1"}, (c,))
    q = p.rename({"a": "x", "b": "y"})
    assert q.keys == (key("x"),)
    assert q.fds == (fd("x", "y", lax=True, nn_rhs=True),)
    assert q.notnull == {"x"}
    assert q.consts == {"y": "1"}
    assert q.conds == (Cond("x", "=", "1", key=key("x"), fd=fd("x", "y")),)
    assert c.terms() == {"a", "b"}


def test_keys_as_fds():
    p = Props(keys=(key("id"), key("email", strict=False), Key(F([ALL]))), notnull=F(["id"]))
    fds = p.keys_as_fds(["id", "email", "name"])
    assert FD(F(["id"]), F(["email", "name"])) in fds
    assert FD(F(["email"]), F(["id", "name"]), lax=True) in fds
    assert len(fds) == 2


def test_trivial_dependencies_are_not_stored():
    assert Props().with_fds([fd("a b", "a")]).fds == ()
