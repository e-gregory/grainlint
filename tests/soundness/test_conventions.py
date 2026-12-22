"""Convention packs against data that follows the convention.

A pack's keys are assumptions about the data.  Given tables that satisfy them (and nothing
more: NULL transaction hashes, repeated attributes, several logs per transaction), every fact
inferred with the pack's help must hold on the rows DuckDB returns, and every join labelled
"at most one match" must match at most one row.

The same queries also cover ``SELECT *`` over tables whose columns the analyzer does not know.
"""

from __future__ import annotations

import random

import duckdb
import pytest

from grainlint import Analyzer, Catalog
from grainlint.conventions import load_conventions

from .test_rule_examples import check

SWAP = "a_ethereum.pair_evt_swap"
MINT = "a_ethereum.pair_evt_mint"
CALL = "a_ethereum.router_call_swap"
QUERIES = [
    f"select * from {SWAP}",
    f"select evt_tx_hash as tx_hash, evt_index, amount from {SWAP}",
    f"select evt_tx_hash, evt_block_number, evt_block_time, count(*) n from {SWAP} group by 1, 2, 3",
    f"select evt_block_number, evt_block_time, evt_block_date, sum(amount) a from {SWAP} group by 1, 2, 3",
    f"select s.evt_tx_hash, s.evt_index, m.amount from {SWAP} s join {MINT} m on m.evt_tx_hash = s.evt_tx_hash",
    (
        f"select s.evt_tx_hash, s.evt_index, m.amount from {SWAP} s left join {MINT} m "
        "on m.evt_tx_hash = s.evt_tx_hash and m.evt_index = s.evt_index"
    ),
    f"select s.evt_tx_hash, s.evt_index, l.topic from {SWAP} s join ethereum.logs l on l.tx_hash = s.evt_tx_hash and l.index = s.evt_index",
    f"select s.evt_tx_hash, s.evt_index, l.topic from {SWAP} s left join ethereum.logs l on l.tx_hash = s.evt_tx_hash",
    f"select s.evt_tx_hash, s.evt_index, m.evt_index as mint_index from {SWAP} s join {MINT} m on m.pool = s.pool",
    (
        f"select c.call_tx_hash, c.call_trace_address, s.amount from {CALL} c join {SWAP} s "
        "on s.evt_tx_hash = c.call_tx_hash and s.evt_block_number = c.call_block_number"
    ),
    (
        f"select call_tx_hash, call_block_number, amount from (select *, row_number() over (partition by call_tx_hash, call_block_time, "
        f"amount order by call_trace_address) rn from {CALL}) where rn = 1"
    ),
    (
        f"select s.evt_tx_hash, s.evt_index, r.amount from {SWAP} s left join (select * from (select *, row_number() over ("
        f"partition by call_tx_hash, call_block_time, amount order by call_trace_address) rn from {CALL}) where rn = 1) r "
        "on r.call_tx_hash = s.evt_tx_hash and r.call_block_number = s.evt_block_number and r.amount = s.amount"
    ),
    f"select evt_tx_hash, evt_index, 'swap' as kind from {SWAP} union all select evt_tx_hash, evt_index, 'mint' from {MINT}",
    f"select evt_tx_hash, evt_index from {SWAP} union all select evt_tx_hash, evt_index from {MINT}",
    "select tx_id, outer_instruction_index, data from solana.instruction_calls where inner_instruction_index is null",
    "select tx_id, block_slot, block_date, count(*) n from solana.instruction_calls group by 1, 2, 3",
    "select tx_id, outer_instruction_index, inner_instruction_index from solana.instruction_calls",
    (
        "select i.tx_id, c.amount from solana.instruction_calls i join j_solana.jup_call_route c on c.call_tx_id = i.tx_id "
        "and c.call_outer_instruction_index = i.outer_instruction_index"
    ),
    (
        "select i.tx_id, i.outer_instruction_index, i.inner_instruction_index, c.amount from solana.instruction_calls i "
        "join j_solana.jup_call_route c on c.call_tx_id = i.tx_id and c.call_outer_instruction_index = i.outer_instruction_index "
        "and c.call_inner_instruction_index is not distinct from i.inner_instruction_index"
    ),
    "select block_month, block_date, token, sum(x) x from spell.trades group by 1, 2, 3",
    (
        "with u as (select block_month, block_date, token, sum(x) x from spell.trades group by 1, 2, 3 union all "
        "select block_month, block_date, token, sum(y) from spell.trades group by 1, 2, 3) "
        "select block_month, block_date, token, sum(x) x from u group by 1, 2, 3"
    ),
    "select block_time, block_date, block_month, count(*) n from spell.trades group by 1, 2, 3",
    # SELECT * over tables with unknown columns
    "select * from (select *, row_number() over (partition by token, block_date order by x desc) as rn from spell.trades) t where rn = 1",
    "select token, y from (select *, row_number() over (partition by token order by x desc, y) as rn from spell.trades) t where rn = 1",
    (
        "with d as (select t.*, row_number() over (partition by t.token order by t.x, t.y) = 1 as is_first from spell.trades t) "
        "select * from d where is_first"
    ),
    f"select * from {SWAP} s join {MINT} m on m.evt_tx_hash = s.evt_tx_hash and m.evt_index = s.evt_index",
]


def database(seed: int) -> duckdb.DuckDBPyConnection:
    rng = random.Random(seed)
    con = duckdb.connect()
    for schema in ("a_ethereum", "ethereum", "solana", "j_solana", "spell"):
        con.execute(f"create schema {schema}")
    txs = [(f"0x{i:02x}", 100 + i // 3) for i in range(rng.randint(3, 9))]  # several transactions per block

    def block(n: int) -> list:
        return [n, n * 12, n * 12 // 100]  # number, time, date: functions of the block

    for table in ("pair_evt_swap", "pair_evt_mint"):
        con.execute(
            f"create table a_ethereum.{table} (evt_tx_hash varchar, evt_index integer, evt_block_number integer, "
            "evt_block_time integer, evt_block_date integer, contract_address varchar, pool varchar, amount integer)"
        )
        seen: set[tuple[str | None, int | None]] = set()
        for _ in range(rng.randint(5, 30)):
            tx: str | None
            idx: int | None
            tx, n = rng.choice(txs)
            idx = rng.randint(0, 5)
            if rng.random() < 0.1:
                tx, idx = None, rng.choice([None, idx])  # NULL keys are outside a lax key: anything goes
                n = rng.randint(100, 104)
            elif (tx, idx) in seen:
                continue
            seen.add((tx, idx))
            con.execute(
                f"insert into a_ethereum.{table} values (?, ?, ?, ?, ?, ?, ?, ?)",
                [tx, idx, *block(n), rng.choice(["c1", "c2"]), rng.choice(["p1", "p2", None]), rng.randint(1, 3)],
            )
    con.execute(
        "create table a_ethereum.router_call_swap (call_tx_hash varchar, call_trace_address varchar, "
        "call_block_number integer, call_block_time integer, call_block_date integer, amount integer)"
    )
    con.execute(
        "create table ethereum.logs (tx_hash varchar, index integer, block_number integer, block_time integer, "
        "block_date integer, topic varchar)"
    )
    seen = set()
    for _ in range(rng.randint(5, 30)):
        tx, n = rng.choice(txs)
        k = rng.randint(0, 5)
        if (tx, k) in seen:
            continue
        seen.add((tx, k))
        con.execute(
            "insert into a_ethereum.router_call_swap values (?, ?, ?, ?, ?, ?)",
            [tx, str(k), *block(n), rng.randint(1, 3)],
        )
        con.execute("insert into ethereum.logs values (?, ?, ?, ?, ?, ?)", [tx, k, *block(n), rng.choice(["a", "b"])])
    con.execute(
        "create table solana.instruction_calls (tx_id varchar, outer_instruction_index integer, "
        "inner_instruction_index integer, block_slot integer, block_time integer, block_date integer, data varchar)"
    )
    con.execute(
        "create table j_solana.jup_call_route (call_tx_id varchar, call_outer_instruction_index integer, "
        "call_inner_instruction_index integer, call_block_slot integer, call_block_time integer, call_block_date integer, amount integer)"
    )
    seen_keys: set[tuple[str, int, int | None]] = set()
    for _ in range(rng.randint(5, 30)):
        tx, n = rng.choice(txs)
        key = (tx, rng.randint(0, 2), rng.choice([None, None, 0, 1]))  # NULL inner index: the top-level instruction
        if key in seen_keys:
            continue
        seen_keys.add(key)
        con.execute(
            "insert into solana.instruction_calls values (?, ?, ?, ?, ?, ?, ?)",
            [*key, *block(n), rng.choice(["x", "y"])],
        )
        if rng.random() < 0.6:
            con.execute(
                "insert into j_solana.jup_call_route values (?, ?, ?, ?, ?, ?, ?)", [*key, *block(n), rng.randint(1, 3)]
            )
    con.execute(
        "create table spell.trades (block_time integer, block_date integer, block_month integer, token varchar, x integer, y integer)"
    )
    for _ in range(rng.randint(5, 40)):
        t = None if rng.random() < 0.1 else rng.randint(0, 400)
        con.execute("insert into spell.trades values (?, ?, ?, ?, ?, ?)",
                    [t, None if t is None else t // 10, None if t is None else t // 100, rng.choice(["a", "b", None]),
                     rng.randint(0, 3), rng.randint(0, 3)])  # fmt: skip
    return con


@pytest.fixture(scope="module")
def dbs():
    cons = [database(seed) for seed in range(8)]
    yield cons
    for con in cons:
        con.close()


def analyzer() -> Analyzer:
    cat = Catalog()
    cat.conventions = load_conventions(["dune"])
    return Analyzer(cat, "duckdb")


@pytest.mark.parametrize("sql", QUERIES)
def test_facts_inferred_with_a_pack_hold_on_conforming_data(sql, dbs):
    a = analyzer().analyze(sql)
    assert a.error is None, a.error
    for con in dbs:
        violations = check(con, sql, a)
        assert not violations, f"{sql}\ngrain: {a.grain}\n" + "\n".join(map(str, violations))


def test_the_queries_exercise_the_pack():
    an = analyzer()
    grains = [an.analyze(sql).rel for sql in QUERIES]
    assert sum(any("convention:dune" in k.basis for k in r.keys) for r in grains) >= 8
    assert sum(bool(r.keys) for r in grains) >= 18


@pytest.mark.parametrize("sql", [q for q in QUERIES if " join " in q and "row_number" not in q])
def test_join_labels_hold_on_conforming_data(sql, dbs):
    """A join labelled many-to-one or one-to-one matches at most one right row per left row."""
    a = analyzer().analyze(sql)
    (j,) = a.joins
    if j.right_unique is not True:
        return
    body = sql[sql.index(" from ") :]
    left_alias = body.split()[2]
    for con in dbs:
        worst = con.execute(
            f"select coalesce(max(n), 0) from (select count(*) n {body} group by {left_alias}.rowid)"
        ).fetchone()[0]
        assert worst <= 1, f"{sql}\n{j.message}\na left row matched {worst} rows"
