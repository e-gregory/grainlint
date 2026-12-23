"""End to end: build a real dbt project, then hold grainlint's claims against the built tables."""

from __future__ import annotations

import duckdb
import pytest

from grainlint.dbt import analyze_manifest, load_manifest
from tests.support.oracle import check_relation

pytestmark = [pytest.mark.dbt, pytest.mark.slow]

GRAINS = {
    "stg_customers": "(customer_id)",
    "stg_orders": "(order_id)",
    "stg_order_items": "(order_item_id) | (line_no, order_id)",
    "stg_payments": "(payment_id)",
    "stg_products": "(product_id) | (sku)",
    "stg_events": "(event_id)",
    "customer_orders": "(customer_id)",
    "order_items_enriched": "(order_item_id) | (line_no, order_id)",
    "order_revenue": "(order_id)",
    "order_revenue_buggy": "(order_id)",
    "customer_payments": "(payment_id)",
    "latest_event": "(event_id) | (user_id)",
    "customer_360": "(customer_id)",
    "daily_activity": "(activity_date, user_id)",
    "activity_feed": "(source, source_id)",
    "region_sales": "(region, status)",
    "customers_snapshot": "(dbt_scd_id) | (customer_id, dbt_valid_from)?",
    "current_customers": "(customer_id)?",
}


@pytest.fixture(scope="module")
def pa(shop_build):
    return analyze_manifest(load_manifest(shop_build.manifest))


@pytest.fixture(scope="module")
def con(shop_build):
    c = duckdb.connect(str(shop_build.db), read_only=True)
    yield c
    c.close()


def test_every_model_is_analysed(pa):
    assert {r.name: r.status for r in pa.models() if r.status != "ok"} == {}
    assert len(pa.models()) == len(GRAINS)


@pytest.mark.parametrize("model,grain", sorted(GRAINS.items()))
def test_grain(pa, model, grain):
    assert pa.by_name(model).grain == grain


@pytest.mark.parametrize("model", sorted(GRAINS))
def test_inferred_facts_hold_on_the_built_table(pa, con, model):
    """Ground truth: every key / NOT NULL / FD claimed for a model is true of the table dbt built."""
    r = pa.by_name(model)
    table = r.node.relation_name
    assert check_relation(con, table, r.known) == []
    if r.node.resource_type == "model" and r.node.materialized in ("table", "view"):
        # for these the stored relation is exactly the SELECT, so the pre-test inference must hold too
        assert check_relation(con, table, r.inferred) == []


def test_tests_judged_redundant_do_pass(pa, shop_build):
    status = shop_build.results()
    judged = [(r.name, t) for r in pa.models() for t in r.tests]
    assert len(judged) == 20
    for name, t in judged:
        if t.verdict in ("proven", "implied"):
            assert status[t.test.unique_id] == "pass", (name, t.test.name, t.test.columns)


def test_the_only_unproven_test_is_the_one_that_really_fails(pa, shop_build):
    status = shop_build.results()
    unproven = [(r.name, t.test.columns) for r in pa.models() for t in r.tests if t.verdict == "unproven"]
    assert unproven == [("stg_payments", ("order_id",))]
    (t,) = [t for t in pa.by_name("stg_payments").tests if t.test.columns == ("order_id",)]
    assert status[t.test.unique_id] == "warn"  # dbt found duplicates
    assert "warn-only" in t.note


def test_warn_only_test_is_not_trusted_downstream(pa):
    # stg_payments.order_id carries a (failing) warn-severity unique test; nothing may rely on it
    assert pa.by_name("stg_payments").known.key_status(["order_id"]) is None
    assert pa.by_name("customer_payments").known.key_status(["order_id"]) is None


def test_redundant_test_summary(pa):
    s = pa.summary()
    assert (s["unique_tests"], s["unique_tests_proven"], s["unique_tests_proven_without_assumptions"]) == (20, 19, 14)
    proofs = {(r.name, t.test.columns): t.basis for r, t in pa.redundant_tests()}
    assert proofs[("customer_orders", ("customer_id",))] == ["GROUP BY"]
    assert proofs[("stg_events", ("event_id",))] == ["ROW_NUMBER"]
    assert proofs[("stg_customers", ("customer_id",))] == ["test:raw_customers(id)"]
    assert proofs[("current_customers", ("customer_id",))] == ["snapshot current rows"]
    assert "UNION ALL of disjoint branches" in proofs[("activity_feed", ("source", "source_id"))]
    assert "assume:hash" in proofs[("stg_order_items", ("order_item_id",))]


def test_strict_mode_drops_proofs_that_need_assumptions(shop_build):
    from grainlint import Options

    pa = analyze_manifest(load_manifest(shop_build.manifest), options=Options.strict())
    proven = {(r.name, t.test.columns) for r, t in pa.redundant_tests()}
    assert ("stg_order_items", ("order_item_id",)) not in proven  # needs md5 to be collision free
    assert ("customer_orders", ("customer_id",)) in proven
    assert all(not t.assumptions for _, t in pa.redundant_tests())


def test_wider_than_grain_test_is_reported(pa):
    wide = [(r.name, t.test.columns, t.narrower) for r in pa.models() for t in r.tests if t.narrower]
    assert wide == [("order_items_enriched", ("order_id", "line_no", "customer_id"), ("line_no", "order_id"))]


def test_misannotated_grain_is_reported(pa, con):
    ((r, d),) = pa.declared_issues()
    assert (r.name, d.source, d.columns, d.verdict) == ("customer_payments", "meta.grain", ("customer_id",), "unproven")
    assert "(payment_id)" in d.detail
    # and the declared grain really is wrong in the data
    dup = con.execute(f"select count(*) - count(distinct customer_id) from {r.node.relation_name}").fetchone()[0]
    assert dup > 0


def test_fanout_joins(pa):
    fan = sorted((r.name, j.right, j.cardinality) for r, j in pa.fanout_joins())
    assert fan == [
        ("customer_payments", "o", "one_to_many"),
        ("order_revenue_buggy", "i", "many_to_many"),  # the payments fan-out already broke the order grain
        ("order_revenue_buggy", "p", "one_to_many"),
    ]
    # customer_payments declares two grains that disagree: meta.grain says one row per customer, a unique
    # test says one per payment.  The join to orders breaks the first; the join to payments produces the second
    judged = [(j.right, j.severity, j.intent, j.declared) for j in pa.by_name("customer_payments").joins]
    assert judged == [("o", "warning", "breaks", "meta.grain"), ("p", "info", "matches", "unique test")]
    assert pa.unknown_joins() == []


def test_double_counting_is_flagged_and_is_real(pa, con):
    hits = sorted((r.name, i.line, i.message.split(" double counts")[0]) for r, i in pa.double_counts())
    assert hits == [
        ("order_revenue_buggy", 5, "SUM(p.amount)"),
        ("order_revenue_buggy", 6, "SUM(i.qty * i.price)"),
        ("order_revenue_buggy", 7, "SUM(o.amount)"),
    ]
    good = pa.by_name("order_revenue").node.relation_name
    bad = pa.by_name("order_revenue_buggy").node.relation_name
    inflated = con.execute(
        f"select count(*) from {good} g join {bad} b using (order_id) where b.paid_amount > g.paid_amount"
    ).fetchone()[0]
    assert inflated > 0, "the flagged aggregate should really be inflated in the built table"
    # the correct model has no finding
    assert not [1 for r, _ in pa.double_counts() if r.name == "order_revenue"]


def test_incremental_model_key_survives_two_runs(pa, con):
    r = pa.by_name("daily_activity")
    assert r.node.materialized == "incremental"
    (t,) = r.tests
    assert t.verdict == "proven"
    assert "incremental merge on unique_key" in t.basis
    n, d = con.execute(
        f"select count(*), count(distinct (user_id, activity_date)) from {r.node.relation_name}"
    ).fetchone()
    assert n == d > 0


def test_offline_render_matches_dbt_compile(shop_build, pa):
    """A `dbt parse` manifest has no compiled SQL; grainlint's own renderer must reach the same result."""
    parsed = load_manifest(shop_build.parsed_manifest)
    assert all(n.compiled_code is None for n in parsed.nodes.values())
    pb = analyze_manifest(parsed)
    assert {r.name: r.status for r in pb.models() if r.status != "ok"} == {}
    assert {r.name: r.grain for r in pb.models()} == {r.name: r.grain for r in pa.models()}
    assert {r.name for r in pb.models() if r.sql_origin == "rendered"} == set(GRAINS)
    assert {r.name for r in pa.models() if r.sql_origin == "compiled"} == set(GRAINS)

    def verdicts(p):
        return sorted((r.name, t.test.columns, t.verdict) for r in p.models() for t in r.tests)

    assert verdicts(pb) == verdicts(pa)


def test_catalog_export_roundtrip(pa):
    from grainlint import Catalog, analyze

    cat = Catalog.from_dict(pa.catalog().to_dict())
    a = analyze(
        "select c.customer_id, o.order_count from stg_customers c join customer_orders o using (customer_id)",
        cat,
        "duckdb",
    )
    assert (a.grain, [j.cardinality for j in a.joins]) == ("(customer_id)", ["one_to_one"])


def test_playground_lineage_data_for_the_shop_is_current(shop_build):
    """``playground/data/shop`` is generated from this fixture; regenerate it when the fixture changes:

    ``python playground/build.py data --name shop --manifest <built manifest.json> --title "Shop (demo project)"``
    """
    import gzip
    import json
    from pathlib import Path

    from grainlint.lineage import project_lineage

    committed = Path(__file__).resolve().parents[2] / "playground" / "data" / "shop" / "graph.json.gz"
    if not committed.exists():
        pytest.skip("playground data not generated")
    old = json.loads(gzip.decompress(committed.read_bytes()))
    new = project_lineage(analyze_manifest(str(shop_build.manifest)))

    def strip(g):
        return [{k: v for k, v in n.items() if k != "s"} for n in g["nodes"]], g["edges"]

    assert strip(json.loads(json.dumps(new))) == strip(old)
