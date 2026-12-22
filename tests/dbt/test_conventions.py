"""Convention packs in a dbt project: sources get the keys their names promise."""

from __future__ import annotations

import pytest

from grainlint import Options
from grainlint.dbt import analyze_manifest
from grainlint.dbt.manifest import load_manifest

from .mini import Mini

pytestmark = pytest.mark.dbt

SWAP = '"raw"."dex_ethereum"."Pair_evt_Swap"'
CALLS = '"raw"."dex_ethereum"."Router_call_swap"'


def project() -> Mini:
    m = Mini(adapter="trino")
    m.source("dex_ethereum", "Pair_evt_Swap")
    m.source("dex_ethereum", "Router_call_swap")
    m.model("trades", f"select evt_tx_hash as tx_hash, evt_index, amount from {SWAP}",
            materialized="incremental", config={"unique_key": ["tx_hash", "evt_index"], "incremental_strategy": "merge"})  # fmt: skip
    m.combo("trades", ["tx_hash", "evt_index"])
    m.model("with_calls", f"select s.evt_tx_hash as tx_hash, s.evt_index, c.call_trace_address from {SWAP} s "
                          f"join {CALLS} c on c.call_tx_hash = s.evt_tx_hash")  # fmt: skip
    m.model("daily", f"select block_month, block_date, pool, sum(amount) as amount from {SWAP} group by 1, 2, 3",
            materialized="incremental", config={"unique_key": ["block_month", "block_date", "pool"]})  # fmt: skip
    return m


def test_without_a_pack_raw_tables_have_no_grain():
    pa = analyze_manifest(project().data)
    assert pa.conventions == []
    assert pa.by_name("trades").inferred.describe() == "unknown"
    assert [j.cardinality for j in pa.by_name("with_calls").joins] == ["unknown"]


def test_a_pack_gives_sources_their_keys_and_says_so():
    pa = analyze_manifest(project().data, conventions=["dune"])
    assert pa.conventions == ["dune"]
    assert pa.to_dict()["conventions"] == ["dune"]
    src = pa.by_name("dex_ethereum.Pair_evt_Swap")
    assert src.grain == "(evt_index, evt_tx_hash)?"
    trades = pa.by_name("trades")
    assert trades.inferred.describe() == "(evt_index, tx_hash)?"
    assert [d.verdict for d in trades.declared] == ["proven"]
    # the proof of the test rests on the convention: it is listed, and "proven without assumptions" excludes it
    (t,) = trades.tests
    assert t.verdict == "unproven"  # unique_combination_of_columns also counts NULL keys; the convention is lax
    (j,) = pa.by_name("with_calls").joins
    assert j.cardinality == "many_to_many"
    assert j.fans_out
    assert "(c.call_trace_address, c.call_tx_hash)?" in j.message


def test_a_test_proven_by_convention_lists_the_assumption():
    m = project()
    m.unique("trades", "evt_index")  # not implied
    m.model(
        "one_per_log",
        f"select evt_tx_hash, evt_index from {SWAP} where evt_tx_hash is not null and evt_index is not null",
    )
    m.combo("one_per_log", ["evt_tx_hash", "evt_index"])
    pa = analyze_manifest(m.data, conventions=["dune"])
    (t,) = pa.by_name("one_per_log").tests
    assert t.verdict == "proven"
    assert t.assumptions == ["convention:dune"]
    assert pa.redundant_tests(include_assumed=False) == []
    assert pa.summary()["unique_tests_proven_without_assumptions"] == 0


def test_a_key_that_is_wider_only_by_convention_is_not_reported():
    # (block_month, block_date, pool): the month is there for partition pruning
    daily = analyze_manifest(project().data, conventions=["dune"]).by_name("daily")
    assert daily.inferred.describe() == "(block_date, pool)"
    assert [d.verdict for d in daily.declared] == ["proven"]


def test_strict_ignores_packs():
    pa = analyze_manifest(project().data, conventions=["dune"], options=Options.strict())
    assert pa.conventions == []
    assert pa.by_name("trades").inferred.describe() == "unknown"
    assert pa.by_name("dex_ethereum.Pair_evt_Swap").grain == "unknown"


def test_a_project_can_name_its_packs_in_dbt_project_yml(tmp_path):
    (tmp_path / "dbt_project.yml").write_text("name: p\nvars:\n  grainlint:\n    conventions: [dune]\n")
    pa = analyze_manifest(load_manifest(project().data, str(tmp_path)))
    assert pa.conventions == ["dune"]
    assert pa.by_name("trades").inferred.describe() == "(evt_index, tx_hash)?"


def test_a_declared_test_on_a_source_and_a_pack_add_up():
    m = project()
    m.not_null("Pair_evt_Swap", "evt_tx_hash")
    m.not_null("Pair_evt_Swap", "evt_index")
    src = analyze_manifest(m.data, conventions=["dune"]).by_name("dex_ethereum.Pair_evt_Swap")
    assert src.grain == "(evt_index, evt_tx_hash)"
