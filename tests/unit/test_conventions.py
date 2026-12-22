"""Convention packs: keys and dependencies assumed from the name of a relation."""

from __future__ import annotations

import json

import pytest

from grainlint import Analyzer, Catalog, Options
from grainlint.conventions import BUILTIN, Conventions, load_conventions
from grainlint.relation import RelType

DUNE = load_conventions(["dune"])


def analyzer(options: Options | None = None, conventions: Conventions = DUNE) -> Analyzer:
    cat = Catalog.from_dict({"pools": {"columns": ["pool", "token0"], "primary_key": ["pool"]}})
    cat.conventions = conventions
    return Analyzer(cat, "trino", options)


def grain(name: str) -> str:
    return DUNE.apply(RelType.unknown(), [name], source=True).describe()


def test_rules_match_on_schema_and_table():
    assert grain("uniswap_v3_ethereum.Pair_evt_Swap") == "(evt_index, evt_tx_hash)?"
    assert grain("oneinch_ethereum.AggregationRouterV5_call_swap") == "(call_trace_address, call_tx_hash)?"
    assert grain("ethereum.logs") == "(index, tx_hash)?"
    assert grain("polygon.traces") == "(trace_address, tx_hash)?"
    # Solana instructions: a NULL inner index is a value (the top-level instruction), so the key is strict
    assert grain("solana.instruction_calls") == "(inner_instruction_index, outer_instruction_index, tx_id)"
    assert (
        grain("jupiter_v6_solana.jupiter_call_route")
        == "(call_inner_instruction_index, call_outer_instruction_index, call_tx_id)"
    )
    # excluded, or simply not covered
    assert grain("jupiter_v6_solana.jupiter_evt_SwapEvent") == "unknown"
    assert grain("prices.usd") == "unknown"
    assert grain("solana.logs") == "unknown"


def test_a_key_from_a_pack_names_the_pack_in_its_basis():
    rel = DUNE.apply(RelType.unknown(), ["x_ethereum.Pair_evt_Swap"], source=True)
    assert [sorted(k.basis) for k in rel.keys] == [["convention:dune"]]
    assert all(fd.basis == frozenset(["convention:dune"]) for fd in rel.props.fds)


def test_only_scope_any_rules_reach_relations_that_are_not_raw_tables():
    rel = RelType.make(["block_time", "block_date", "block_month", "evt_tx_hash", "evt_index"])
    out = DUNE.apply(rel, ["anything.Pair_evt_Swap"], source=False)
    assert not out.keys
    assert {(tuple(sorted(fd.lhs)), tuple(sorted(fd.rhs))) for fd in out.props.fds} == {
        (("block_time",), ("block_date", "block_month")), (("block_date",), ("block_month",))}  # fmt: skip
    # a relation whose columns are known gets no fact about columns it does not have
    assert DUNE.apply(RelType.make(["block_time", "x"]), ["m"], source=False).props.fds == ()


JOINS = [
    # the transaction alone is part of the key: every log of that transaction matches
    (
        "select s.evt_index from a_ethereum.P_evt_Swap s join b_ethereum.T_evt_Transfer t on t.evt_tx_hash = s.evt_tx_hash",
        ["many_to_many"],
    ),
    ("select p.pool from pools p join a_ethereum.P_evt_Swap s on s.evt_tx_hash = p.pool", ["one_to_many"]),
    # the whole key: at most one row
    (
        "select s.evt_index from a_ethereum.P_evt_Swap s join ethereum.logs l on l.tx_hash = s.evt_tx_hash and l.index = s.evt_index",
        ["one_to_one"],
    ),
    # a lookup on a column the convention says nothing about stays unknown, not a fan-out
    (
        "select s.evt_index from a_ethereum.P_evt_Swap s join b_ethereum.F_evt_PairCreated f on f.pair = s.contract_address",
        ["unknown"],
    ),
    ("select s.evt_index from a_ethereum.P_evt_Swap s join pools p on p.pool = s.contract_address", ["many_to_one"]),
]


@pytest.mark.parametrize("sql,cards", JOINS)
def test_joins_to_raw_tables(sql, cards):
    a = analyzer().analyze(sql)
    assert a.error is None
    assert [j.cardinality for j in a.joins] == cards


GRAINS = [
    ("select evt_tx_hash as tx_hash, evt_index, amount from a_ethereum.P_evt_Swap", "(evt_index, tx_hash)?"),
    ("select evt_tx_hash as tx_hash, amount from a_ethereum.P_evt_Swap", "unknown"),
    # the block of a row is the block of its transaction: a dedup partitioned on the block time is
    # unique on the block number too
    (
        (
            "select call_tx_hash, call_block_number, v from (select *, row_number() over (partition by call_tx_hash, "
            "call_block_time, v order by call_trace_address) rn from a_ethereum.M_call_getRoyalty) where rn = 1"
        ),
        "(call_tx_hash, v)?",
    ),
    # the month is a function of the day in every relation, a UNION ALL of two aggregations included
    (
        (
            "with u as (select block_month, block_date, token, sum(x) x from t group by 1, 2, 3 union all "
            "select block_month, block_date, token, sum(y) from t group by 1, 2, 3) "
            "select block_month, block_date, token, sum(x) x from u group by 1, 2, 3"
        ),
        "(block_date, token)",
    ),
    (
        "select tx_id, outer_instruction_index from solana.instruction_calls where inner_instruction_index is null",
        "(outer_instruction_index, tx_id)",
    ),
]


@pytest.mark.parametrize("sql,expected", GRAINS)
def test_grains_over_raw_tables(sql, expected):
    a = analyzer().analyze(sql)
    assert a.error is None
    assert a.grain == expected


@pytest.mark.parametrize("sql", [s for s, _ in JOINS[:3]] + [s for s, g in GRAINS if g != "unknown"])
def test_strict_ignores_every_pack(sql):
    a = analyzer(Options.strict()).analyze(sql)
    assert not any("convention" in b for k in a.rel.keys for b in k.basis)
    assert all(j.cardinality in ("unknown", "many_to_one") for j in a.joins)
    b = analyzer(conventions=Conventions()).analyze(sql)
    assert [j.cardinality for j in a.joins] == [j.cardinality for j in b.joins]


def test_a_pack_from_a_file(tmp_path):
    spec = {"rules": [{"match": "raw_*.*_events", "exclude": "raw_legacy.*", "unique": [["event_id"]], "keys": [["batch", "line"]],
                       "depends": {"event_id": ["user_id"]}, "derived": {"a, b": "c"}, "not_null": ["event_id"]}]}  # fmt: skip
    path = tmp_path / "warehouse.json"
    path.write_text(json.dumps(spec))
    conv = load_conventions([str(path)])
    assert conv.names == ["warehouse"]
    rel = conv.apply(RelType.unknown(), ["raw_app.click_events"], source=True)
    assert rel.describe() == "(event_id) | (batch, line)"
    assert sorted(rel.keys[0].basis) == ["convention:warehouse"]
    assert {(tuple(sorted(fd.lhs)), fd.lax) for fd in rel.props.fds} == {(("event_id",), True), (("a", "b"), False)}
    assert not conv.apply(RelType.unknown(), ["raw_legacy.click_events"], source=True).keys
    yml = tmp_path / "w.yml"
    yml.write_text("rules:\n  - match: 'a.*'\n    unique: [[id]]\n")
    assert load_conventions([str(yml)]).apply(RelType.unknown(), ["A.T"], source=True).describe() == "(id)?"


@pytest.mark.parametrize("spec, message", [
    ("nope", "unknown convention pack"),
    ({"rules": [{"unique": [["a"]]}]}, "needs a 'match' pattern"),
    ({"rules": [{"match": "*", "key": [["a"]]}]}, "unknown key"),
    ({"rules": [{"match": "*", "scope": "all"}]}, "scope must be"),
    ({"name": "x"}, "a mapping with a 'rules' list"),
])  # fmt: skip
def test_a_malformed_pack_is_an_error(spec, message):
    with pytest.raises(ValueError, match=message):
        load_conventions([spec])


def test_no_pack_is_built_in_by_accident():
    assert sorted(BUILTIN) == ["dune"]
    assert not Catalog().conventions
    assert not load_conventions(None)
