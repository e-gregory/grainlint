"""Model-based tests of the key / FD algebra.

The model is a tiny in-memory table.  Hypothesis draws the rows, we read off
every fact that is *true of those rows* (keys, dependencies, NOT NULL), hand a
random subset of the true facts to :class:`Props`, and then require that
everything Props derives from them is true of the rows as well.  This checks
the inference rules themselves against the definition of a key, without SQL,
a parser or a database in the way.

The linear-time closure is also compared with a ten-line fixpoint.
"""

from __future__ import annotations

from itertools import combinations

from hypothesis import given, settings
from hypothesis import strategies as st

from grainlint.props import FD, Key, Props, _prune, _wild

F = frozenset
COLS = ("a", "b", "c", "d")
Row = dict


# --------------------------------------------------------------- the model
def agree(r: Row, s: Row, cols) -> bool:
    return all(r[c] == s[c] for c in cols)  # None == None: NULLs compare equal


def nonnull(r: Row, cols) -> bool:
    return all(r[c] is not None for c in cols)


def holds_key(rows: list[Row], cols, strict: bool, given_nn=()) -> bool:
    """``given_nn``: only rows where these columns are non-NULL are considered."""
    pool = [r for r in rows if nonnull(r, given_nn)]
    if not strict:
        pool = [r for r in pool if nonnull(r, cols)]
    return not any(agree(r, s, cols) for r, s in combinations(pool, 2))


def holds_fd(rows: list[Row], lhs, rhs, lax: bool, given_nn=()) -> bool:
    pool = [r for r in rows if nonnull(r, given_nn)]
    if lax:
        pool = [r for r in pool if nonnull(r, lhs)]
    return all(agree(r, s, rhs) for r, s in combinations(pool, 2) if agree(r, s, lhs))


def holds_nn_rhs(rows: list[Row], lhs, rhs) -> bool:
    return all(nonnull(r, rhs) for r in rows if nonnull(r, lhs))


def subsets(max_size: int):
    for n in range(max_size + 1):
        for xs in combinations(COLS, n):
            yield F(xs)


def true_facts(rows: list[Row]):
    """Every key, single-column dependency and NOT NULL fact that holds in ``rows``."""
    keys, fds = [], []
    for xs in subsets(3):
        if holds_key(rows, xs, True):
            keys.append(Key(xs, True, F([f"k:{''.join(sorted(xs))}"])))
        elif xs and holds_key(rows, xs, False):
            keys.append(Key(xs, False, F([f"k:{''.join(sorted(xs))}?"])))
    for lhs in subsets(2):
        for c in COLS:
            if c in lhs:
                continue
            rhs = F([c])
            nn = holds_nn_rhs(rows, lhs, rhs)
            label = F([f"fd:{''.join(sorted(lhs))}>{c}"])
            if holds_fd(rows, lhs, rhs, False):
                fds.append(FD(lhs, rhs, False, nn, label))
            elif lhs and holds_fd(rows, lhs, rhs, True):
                fds.append(FD(lhs, rhs, True, nn, label))
    notnull = [c for c in COLS if all(r[c] is not None for r in rows)]
    return keys, fds, notnull


value = st.sampled_from([None, 0, 1, 2])
rows_st = st.lists(st.fixed_dictionaries(dict.fromkeys(COLS, value)), max_size=6)
cols_st = st.sets(st.sampled_from(COLS)).map(F)


@st.composite
def world(draw):
    """Rows plus a Props holding a random subset of the facts true of them."""
    rows = draw(rows_st)
    keys, fds, notnull = true_facts(rows)
    pick = lambda xs: draw(st.lists(st.sampled_from(xs), unique=True, max_size=8)) if xs else []  # noqa: E731
    # A weaker statement of a true fact is still true, and exercises the paths
    # where strength has to be recovered from other facts.
    ks = [Key(k.cols, k.strict and (not k.cols or draw(st.booleans())), k.basis) for k in pick(keys)]
    fs = [
        FD(f.lhs, f.rhs, f.lax or (bool(f.lhs) and draw(st.booleans())), f.nn_rhs and draw(st.booleans()), f.basis)
        for f in pick(fds)
    ]
    props = Props(tuple(ks), tuple(fs), F(pick(notnull)))
    return rows, props


def check_sound(rows: list[Row], p: Props, cols=COLS) -> None:
    """Every fact stated by ``p`` is true of ``rows``."""
    for k in p.keys:
        assert k.cols <= set(cols)
        assert holds_key(rows, k.cols, k.strict), f"key {sorted(k.cols)} strict={k.strict}"
    for f in p.fds:
        assert (f.lhs | f.rhs) <= set(cols)
        assert holds_fd(rows, f.lhs, f.rhs, f.lax), f"fd {sorted(f.lhs)} -> {sorted(f.rhs)} lax={f.lax}"
        if f.nn_rhs:
            assert holds_nn_rhs(rows, f.lhs, f.rhs), f"nn_rhs {sorted(f.lhs)} -> {sorted(f.rhs)}"
    for c in p.notnull:
        assert all(r[c] is not None for r in rows), f"notnull {c}"


SETTINGS = settings(max_examples=400, deadline=None)


# ------------------------------------------------------------------ closure
def naive_closure(p: Props, seed, assume_nn=()):
    cols, nn = set(seed), set(p.notnull) | set(assume_nn)
    changed = True
    while changed:
        changed = False
        for f in p.fds:
            if not all(c in cols or (_wild(c) or "") in cols for c in f.lhs):
                continue
            lhs_nn = f.lhs <= nn
            if f.lax and not lhs_nn:
                continue
            if not f.rhs <= cols:
                cols |= f.rhs
                changed = True
            if f.nn_rhs and lhs_nn and not f.rhs <= nn:
                nn |= f.rhs
                changed = True
    return cols, nn


@SETTINGS
@given(world(), cols_st, st.booleans())
def test_closure_matches_the_naive_fixpoint(w, seed, assume):
    _, p = w
    cl = p.closure(seed, assume_nn=seed if assume else ())
    cols, nn = naive_closure(p, seed, seed if assume else ())
    assert cl.cols == cols
    assert cl.nn == nn


@SETTINGS
@given(world(), cols_st)
def test_closure_is_sound(w, seed):
    rows, p = w
    cl = p.closure(seed)
    assert holds_fd(rows, seed, cl.cols, lax=False)
    assert all(r[c] is not None for r in rows for c in cl.nn)
    # under the assumption that the seed is non-NULL, facts hold on the rows where it is
    cl = p.closure(seed, assume_nn=seed)
    assert holds_fd(rows, seed, cl.cols, lax=True)
    assert all(r[c] is not None for r in rows if nonnull(r, seed) for c in cl.nn)


@SETTINGS
@given(world(), cols_st, cols_st)
def test_closure_is_extensive_monotone_and_idempotent(w, x, y):
    _, p = w
    cx, cxy = p.closure(x), p.closure(x | y)
    assert x <= cx.cols
    assert cx.cols <= cxy.cols
    assert cx.nn <= cxy.nn
    assert p.closure(cx.cols).cols == cx.cols


@SETTINGS
@given(world(), cols_st)
def test_explain_names_only_facts_that_were_supplied(w, seed):
    _, p = w
    cl = p.closure(seed)
    labels = {b for f in p.fds for b in f.basis}
    assert cl.explain(cl.cols) <= labels
    assert cl.explain(seed) == F() or any(c in cl.via for c in seed)


# --------------------------------------------------------------------- keys
@SETTINGS
@given(world(), cols_st)
def test_key_status_is_sound(w, cols):
    rows, p = w
    st_ = p.key_status(cols)
    if st_ is None:
        return
    status, basis = st_
    assert holds_key(rows, cols, strict=(status == "strict"))
    assert basis <= {b for k in p.keys for b in k.basis} | {b for f in p.fds for b in f.basis}


@SETTINGS
@given(world(), cols_st, cols_st)
def test_a_superset_of_a_key_is_a_key(w, x, y):
    _, p = w
    if p.is_strict_key(x):
        assert p.is_strict_key(x | y)
    # (lax keys are not closed under supersets: an extra NULL-able column hides rows)


@SETTINGS
@given(world(), st.lists(st.sampled_from(COLS), unique=True))
def test_candidate_keys_are_sound_visible_and_minimal(w, visible):
    rows, p = w
    keys = p.candidate_keys(visible)
    for k in keys:
        assert k.cols <= set(visible)
        assert holds_key(rows, k.cols, k.strict)
        status = p.key_status(k.cols)
        assert status is not None
        assert status[0] == "strict" or not k.strict
        for c in k.cols:  # no column can be dropped and still be derivable as a key of that strength
            smaller = p.key_status(k.cols - {c})
            assert smaller is None or (k.strict and smaller[0] == "lax"), f"{sorted(k.cols)} is not minimal"
    assert keys == _prune(keys)


@SETTINGS
@given(world(), st.lists(st.sampled_from(COLS), unique=True))
def test_candidate_keys_find_a_key_whenever_the_visible_columns_form_one(w, visible):
    _, p = w
    status = p.key_status(visible)
    keys = p.candidate_keys(visible)
    if status is None:
        assert keys == []
    else:
        assert keys, f"{visible} is a {status[0]} key but no candidate key was found"
        if status[0] == "strict":
            assert any(k.strict for k in keys)


# --------------------------------------------------------------- projection
@SETTINGS
@given(world(), st.lists(st.sampled_from(COLS), unique=True))
def test_projection_is_sound(w, visible):
    rows, p = w
    q = p.project(visible)
    projected = [{c: r[c] for c in visible} for r in rows]  # bag projection: duplicates stay
    check_sound(projected, q, visible)


@SETTINGS
@given(world(), st.lists(st.sampled_from(COLS), unique=True), cols_st)
def test_projection_neither_invents_nor_forgets_keys(w, visible, x):
    _, p = w
    q = p.project(visible)
    x = x & F(visible)
    before, after = p.key_status(x), q.key_status(x)
    if after is not None:
        assert before is not None, "projection invented a key"
        assert not (after[0] == "strict" and before[0] == "lax")
    if before is not None and before[0] == "strict":
        forgot = f"projection onto {visible} forgot the key {sorted(x)}"
        assert after is not None, forgot
        assert after[0] == "strict", forgot


@SETTINGS
@given(world(), st.lists(st.sampled_from(COLS), unique=True), cols_st)
def test_projection_keeps_strict_dependencies_between_visible_columns(w, visible, x):
    _, p = w
    q = p.project(visible)
    x = x & F(visible)
    want = {c for c in visible if p.closure(x).has(c)}
    assert q.closure(x).cols == want | x


@SETTINGS
@given(world())
def test_distinct_makes_all_columns_a_key(w):
    rows, p = w
    q = p.project(COLS, all_key=True)
    distinct = [dict(t) for t in {tuple(sorted(r.items(), key=lambda kv: kv[0])) for r in rows}]
    check_sound(distinct, q)
    assert q.keys


# ----------------------------------------------------------------- builders
@SETTINGS
@given(world())
def test_prune_keeps_an_equivalent_set_of_keys(w):
    rows, _p = w
    keys, _, _ = true_facts(rows)
    kept = _prune(keys)
    for k in keys:
        assert any(o.cols <= k.cols and (o.strict or not k.strict) for o in kept), f"{k} was dropped without a witness"
    for a, b in combinations(kept, 2):
        assert not (a.cols <= b.cols and (a.strict or not b.strict))
        assert not (b.cols <= a.cols and (b.strict or not a.strict))


@SETTINGS
@given(world())
def test_adding_true_not_null_facts_stays_sound_and_only_strengthens(w):
    rows, p = w
    _, _, notnull = true_facts(rows)
    q = p.with_notnull(notnull)
    check_sound(rows, q)
    for xs in subsets(4):
        before, after = p.key_status(xs), q.key_status(xs)
        if before is not None:
            assert after is not None
            assert not (before[0] == "strict" and after[0] == "lax")


@SETTINGS
@given(world(), st.permutations(COLS))
def test_renaming_columns_commutes_with_inference(w, perm):
    _, p = w
    m = dict(zip(COLS, perm, strict=True))
    q = p.rename(m)
    for xs in subsets(2):
        ys = F(m[c] for c in xs)
        a, b = p.key_status(xs), q.key_status(ys)
        assert (a is None) == (b is None)
        if a is not None:
            assert a[0] == b[0]
        assert F(m[c] for c in p.closure(xs).cols) == q.closure(ys).cols
