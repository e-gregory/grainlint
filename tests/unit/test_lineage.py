"""Lineage export: grain per node, join cardinality per edge, static files for the playground."""

from __future__ import annotations

import gzip
import json

from grainlint.dbt import analyze_manifest
from grainlint.lineage import edge_class, node_detail, project_lineage, write_site_data
from grainlint.relation import Catalog
from tests.dbt.mini import Mini


def project():
    m = Mini()
    m.seed("raw_orders", ["id", "customer_id", "amount"])
    m.seed("raw_items", ["order_id", "line_no", "qty"])
    m.seed("raw_notes", ["order_id", "note"])
    m.unique("raw_orders", "id")
    m.not_null("raw_orders", "id")
    m.combo("raw_items", ["order_id", "line_no"])
    m.model("orders", 'select id as order_id, customer_id, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("orders", "order_id")
    m.model("items", 'select order_id, line_no, qty from "db"."main"."raw_items"', deps=["raw_items"])
    m.model(
        "order_totals",
        "select o.order_id, sum(o.amount) as amount, sum(i.qty) as qty\n"
        'from "db"."main"."orders" o\n'
        'join "db"."main"."items" i on i.order_id = o.order_id\n'
        'left join "db"."main"."raw_notes" n on n.order_id = o.order_id\n'
        "group by 1",
        deps=["orders", "items", "raw_notes"],
        meta={"grain": ["order_id"]},
    )
    m.model("item_orders", 'select i.order_id, i.line_no, o.customer_id from "db"."main"."items" i\njoin "db"."main"."orders" o on o.order_id = i.order_id',
            deps=["items", "orders"])  # fmt: skip
    return analyze_manifest(m.data)


def edges(g):
    return {(g["nodes"][e[0]]["name"], g["nodes"][e[1]]["name"]): e for e in g["edges"]}


def test_graph_has_grain_on_every_node_and_cardinality_on_every_edge():
    g = project_lineage(project())
    nodes = {n["name"]: n for n in g["nodes"]}
    assert nodes["orders"]["grain"] == "(order_id)"
    assert nodes["orders"]["origin"] == "inferred"
    assert nodes["raw_orders"]["grain"] == "(id)"
    assert nodes["raw_orders"]["origin"] == "tested"
    assert nodes["raw_notes"]["grain"] == "unknown"
    assert nodes["raw_notes"]["origin"] == "unknown"
    assert nodes["order_totals"]["grain"] == "(order_id)"
    assert nodes["orders"]["tests"] == {"proven": 1}
    e = edges(g)
    assert e[("raw_orders", "orders")][2] == "from"
    assert e[("items", "order_totals")][2] == "one_to_many"
    assert e[("orders", "order_totals")][2] == "one_to_many"  # the first join's left side shares its verdict
    assert e[("raw_notes", "order_totals")][2] == "unknown"
    assert e[("orders", "item_orders")][2] == "many_to_one"
    assert e[("items", "item_orders")][2] == "many_to_one"
    # [line, cardinality, side] for each join that brings the upstream in
    assert e[("items", "order_totals")][3] == [[3, "one_to_many", "right"]]
    assert e[("raw_notes", "order_totals")][3] == [[4, "unknown", "right"]]


def test_a_later_fan_out_is_not_charged_to_relations_already_joined():
    e = edges(project_lineage(project()))
    # `orders` sits on the left of the line-4 join as well, but only as part of (orders x items)
    assert [j[0] for j in e[("orders", "order_totals")][3]] == [3]


def test_node_flags_count_findings():
    g = project_lineage(project())
    n = {x["name"]: x for x in g["nodes"]}["order_totals"]
    assert n["fanout"] == 1
    assert n["unknown"] == 1
    assert n["double"] == 1
    assert "fanout" not in {x["name"]: x for x in g["nodes"]}["item_orders"]


def test_edge_class_is_the_worst_cardinality():
    assert edge_class([]) == "from"
    assert edge_class([{"cardinality": "many_to_one"}, {"cardinality": "unknown"}]) == "unknown"
    assert (
        edge_class([{"cardinality": "unknown"}, {"cardinality": "one_to_many"}, {"cardinality": "one_to_one"}])
        == "one_to_many"
    )
    assert edge_class([{"cardinality": "many_to_many"}, {"cardinality": "one_to_many"}]) == "many_to_many"


def test_node_detail():
    pa = project()
    d = node_detail(pa.by_name("order_totals"))
    assert d["grain"] == "(order_id)"
    assert d["sql"].startswith("select o.order_id")
    assert [j["cardinality"] for j in d["joins"]] == ["one_to_many", "unknown"]
    assert [i["line"] for i in d["issues"]] == [1]
    assert "double counts" in d["issues"][0]["message"]
    assert d["declared"][0]["source"] == "meta.grain"
    assert d["declared"][0]["verdict"] == "proven"
    assert "model.p." not in d["joins"][0]["message"]  # messages name relations as written
    seed = node_detail(pa.by_name("raw_orders"))
    assert "sql" not in seed
    assert seed["keys"][0]["columns"] == ["id"]
    json.dumps(d)


def read(path, compressed):
    data = path.read_bytes()
    return json.loads(gzip.decompress(data) if compressed else data)


def test_site_data_round_trip(tmp_path):
    pa = project()
    for compressed in (True, False):
        out = tmp_path / ("gz" if compressed else "raw")
        entry = write_site_data(pa, str(out), title="Demo", focus="order_totals", shard_bytes=300, compress=compressed)
        ext = ".json.gz" if compressed else ".json"
        graph = read(out / f"graph{ext}", compressed)
        assert entry["nodes"] == len(graph["nodes"]) == 7
        assert entry["compressed"] is compressed
        assert entry["focus"] == "order_totals"
        assert entry["shards"] == graph["shards"] > 1  # small shards: several files
        assert sorted(p.name for p in out.iterdir()) == sorted(
            [f"graph{ext}", f"catalog{ext}"] + [f"detail-{i}{ext}" for i in range(entry["shards"])]
        )
        seen = {}
        for i in range(entry["shards"]):
            for row in read(out / f"detail-{i}{ext}", compressed):
                assert graph["nodes"][row["i"]]["s"] == i
                assert graph["nodes"][row["i"]]["name"] == row["name"]
                seen[row["i"]] = row
        assert sorted(seen) == list(range(7))
        # the catalog is aligned with the nodes and recreates their grains
        catalog = read(out / f"catalog{ext}", compressed)
        assert len(catalog) == 7
        cat = Catalog.from_dict(dict(catalog))
        for (name, _), node in zip(catalog, graph["nodes"], strict=True):
            assert cat.lookup(name)[0].describe() == node["grain"]


def test_site_data_is_deterministic_and_replaces_old_files(tmp_path):
    pa = project()
    write_site_data(pa, str(tmp_path), shard_bytes=300)
    first = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    (tmp_path / "detail-99.json.gz").write_bytes(b"stale")
    write_site_data(pa, str(tmp_path), shard_bytes=300)
    second = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert "detail-99.json.gz" not in second
    assert {k: v for k, v in first.items() if k != "graph.json.gz"} == {
        k: v for k, v in second.items() if k != "graph.json.gz"
    }
