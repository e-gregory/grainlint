"""A declared unique_key nothing proves: when the query itself shows how a duplicate can arise.

``unknown`` stays silent (most incremental models read tables nobody declared a key for).
These shapes become ``unproven`` or ``nullable`` findings, each replayed from a real fix:

* the rows are one per some finer identity whose columns are not selected (Spellbook #9371, #9901)
* a key that holds in each UNION ALL branch but not across them (Spellbook #9545, #9559)
* a merge key column that is a literal NULL in a branch (GL08)
"""

from __future__ import annotations

import pytest

from grainlint.dbt import analyze_manifest

from .mini import Mini

pytestmark = pytest.mark.dbt

INC = {"materialized": "incremental", "config": {"incremental_strategy": "merge"}}
TRADES = '"db"."main"."all_trades"'
CALLS_IN = '"raw"."dex"."calls_in"'
CALLS_OUT = '"raw"."dex"."calls_out"'


def project() -> Mini:
    m = Mini()
    m.source("dex", "calls_in", ["tx_hash", "trace", "amount"])
    m.source("dex", "calls_out", ["tx_hash", "trace", "amount"])
    m.source("dex", "events")
    for s in ("calls_in", "calls_out"):
        m.combo(s, ["tx_hash", "trace"])
    m.model("all_trades", 'select project, version, tx_hash, evt_index, amount from "raw"."dex"."events"')
    m.combo("all_trades", ["project", "version", "tx_hash", "evt_index"])
    return m


def declared(m: Mini, name: str, sql: str, key: list[str], **kw):
    m.model(name, sql, deps=kw.pop("deps", ["all_trades"]), materialized="incremental",
            config={"incremental_strategy": "merge", "unique_key": key})  # fmt: skip
    (d,) = analyze_manifest(m.data, **kw).by_name(name).declared
    return d


def test_rows_of_a_finer_identity_that_is_not_selected():
    # Spellbook #9371: dex.trades is one row per (project, version, tx_hash, evt_index); other projects share the rest
    d = declared(project(), "mine", f"select 'mine' as project, '1' as version, t.tx_hash, t.evt_index, t.amount from {TRADES} t",
                 ["tx_hash", "evt_index"])  # fmt: skip
    assert d.verdict == "unproven"
    assert "one row per (evt_index, t.project, tx_hash, t.version)" in d.detail
    assert "t.project, t.version are not selected" in d.detail
    assert "test:all_trades" in d.detail


def test_the_fix_filters_the_missing_columns_to_one_value():
    d = declared(project(), "mine", f"select 'mine' as project, '1' as version, t.tx_hash, t.evt_index, t.amount from {TRADES} t "
                                    "where t.project = 'mine' and t.version = '1'", ["tx_hash", "evt_index"])  # fmt: skip
    assert d.verdict == "proven"


def test_a_join_to_an_unknown_relation_does_not_hide_the_finding():
    d = declared(project(), "mine", f"select t.tx_hash, t.evt_index, p.price from {TRADES} t "
                                    'left join "raw"."dex"."events" p on p.tx_hash = t.tx_hash', ["tx_hash", "evt_index"])  # fmt: skip
    assert d.verdict == "unproven"
    assert "t.project, t.version are not selected" in d.detail


def test_nothing_known_about_the_rows_stays_silent():
    d = declared(
        project(), "mine", 'select tx_hash, evt_index from "raw"."dex"."events"', ["tx_hash", "evt_index"], deps=[]
    )
    assert (d.verdict, d.detail) == ("unknown", "")


def test_a_key_per_union_all_branch():
    # Spellbook #9545: ROW_NUMBER() per branch, then UNION ALL, used as the event index
    sql = (f"with a as (select tx_hash, row_number() over (partition by tx_hash order by trace) as evt_index, amount from {CALLS_IN}), "
           f"b as (select tx_hash, row_number() over (partition by tx_hash order by trace) as evt_index, amount from {CALLS_OUT}), "
           "u as (select * from a union all select * from b) select tx_hash, evt_index, amount from u")  # fmt: skip
    d = declared(project(), "trades", sql, ["tx_hash", "evt_index"], deps=[])
    assert d.verdict == "unproven"
    assert d.detail.startswith("(evt_index, tx_hash) is unique within each of the 2 UNION ALL branches")
    # the fix: number the rows after the union
    fixed = (f"with u as (select tx_hash, trace, amount, 'in' as side from {CALLS_IN} union all "
             f"select tx_hash, trace, amount, 'out' from {CALLS_OUT}) "
             "select tx_hash, row_number() over (partition by tx_hash order by side, trace) as evt_index, amount from u")  # fmt: skip
    assert declared(project(), "trades", fixed, ["tx_hash", "evt_index"], deps=[]).verdict == "proven"


def test_union_all_branches_keyed_on_other_columns_than_the_declared_key():
    # Spellbook #9559: the same calls decoded into two tables, a surrogate key computed over the union
    sql = (f"with u as (select tx_hash, trace, amount from {CALLS_IN} union all select tx_hash, trace, amount from {CALLS_OUT}) "
           "select tx_hash, amount, tx_hash || '-' || cast(amount as varchar) as sk from u")  # fmt: skip
    d = declared(project(), "trades", sql, ["sk"], deps=[])
    assert d.verdict == "unproven"
    assert "one row per (trace, tx_hash, <UNION ALL branch>)" in d.detail
    assert "which branch a row came from is not a column" in d.detail


def test_a_merge_key_column_that_is_a_literal_null():
    sql = f"select tx_hash, trace, amount from {CALLS_IN} union all select tx_hash, cast(null as varchar), amount from {CALLS_OUT}"
    d = declared(project(), "trades", sql, ["tx_hash", "trace"], deps=[])
    assert d.verdict == "nullable"
    assert d.detail.startswith("trace is NULL on some rows")
    # filtered out, or not a merge: nothing to say about NULL
    ok = f"select * from ({sql}) where trace is not null"
    assert "NULL on some rows" not in declared(project(), "trades", ok, ["tx_hash", "trace"], deps=[]).detail
    m = project()
    m.model("t", sql, materialized="table", meta={"grain": ["tx_hash", "trace"]})
    assert all("NULL on some rows" not in d.detail for d in analyze_manifest(m.data).by_name("t").declared)


def test_a_fan_out_join_is_still_the_first_thing_to_say():
    sql = f"select c.tx_hash, c.amount from {CALLS_IN} c join {CALLS_OUT} o on o.tx_hash = c.tx_hash"
    d = declared(project(), "trades", sql, ["tx_hash"], deps=[])
    assert d.verdict == "unproven"
    assert "fan-out join" in d.detail


def test_a_pack_marks_nullable_key_columns():
    # Spellbook #8976: inner_instruction_index is NULL for top-level instructions
    m = Mini(adapter="trino")
    m.source("stake_solana", "stake_call_Merge")
    m.source("stake_solana", "stake_call_Split")
    sql = (
        "select call_tx_id as tx_id, call_outer_instruction_index as outer_instruction_index, "
        'call_inner_instruction_index as inner_instruction_index from "raw"."stake_solana"."stake_call_Merge" union all '
        'select call_tx_id, call_outer_instruction_index, call_inner_instruction_index from "raw"."stake_solana"."stake_call_Split"'
    )
    key = ["tx_id", "outer_instruction_index", "inner_instruction_index"]
    d = declared(m, "actions", sql, key, deps=[], conventions=["dune"])
    assert "inner_instruction_index is NULL on some rows" in d.detail
    assert "NULL" not in declared(m, "actions2", sql, key, deps=[]).detail
    fixed = sql.replace("call_inner_instruction_index as", "coalesce(call_inner_instruction_index, 0) as").replace(
        "call_outer_instruction_index, call_inner_instruction_index from",
        "call_outer_instruction_index, coalesce(call_inner_instruction_index, 0) from",
    )
    assert "NULL on some rows" not in declared(m, "actions3", fixed, key, deps=[], conventions=["dune"]).detail
