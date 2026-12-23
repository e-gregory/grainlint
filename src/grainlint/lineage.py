"""Lineage export: a dbt DAG with the grain on every node and the join cardinality on every edge.

``project_lineage`` gives the graph (small enough to load whole, even for
thousands of models); ``node_detail`` gives one node's SQL, keys, joins, tests
and findings; ``write_site_data`` lays both out as static files for the
browser playground (details split into shards that are fetched on demand).
"""

from __future__ import annotations

import gzip
import json
import os
from typing import TYPE_CHECKING, Any

from .relation import key_to_dict

if TYPE_CHECKING:
    from .dbt.project import ModelResult, ProjectAnalysis

#: worst first: the class of an edge is the worst cardinality among the joins that use it
EDGE_ORDER = ["many_to_many", "cross", "one_to_many", "unknown", "range", "explode", "one_to_one", "many_to_one", "semi", "anti"]  # fmt: skip
FANOUT = ("many_to_many", "cross", "one_to_many")


def _kind(r: ModelResult) -> str:
    return r.node.resource_type


def edge_joins(r: ModelResult, upstream_id: str) -> list[dict[str, Any]]:
    """The joins in ``r`` that bring in the upstream node ``upstream_id``.

    A join belongs to the relations on its right-hand side (the ones being
    joined in) and, for the first join of a chain, to the single relation on
    its left.  Relations that are merely somewhere in the accumulated left
    side are not charged with a later join's fan-out.
    """
    out = []
    for j in r.joins:
        on_right = upstream_id in j.right_tables
        on_left = upstream_id in j.left_tables and len(j.left_tables) == 1
        if on_left or on_right:
            out.append({"line": j.line, "cardinality": j.cardinality, "side": "both" if on_left and on_right else "left" if on_left else "right",
                        "message": j.message})  # fmt: skip
    return out


def edge_class(joins: list[dict[str, Any]]) -> str:
    """``from`` when the upstream is only selected from, else the worst join cardinality."""
    cards = {j["cardinality"] for j in joins}
    for c in EDGE_ORDER:
        if c in cards:
            return c
    return "from"


def project_lineage(pa: ProjectAnalysis) -> dict[str, Any]:
    """Nodes and edges of the whole project. Edges are ``[upstream index, downstream index, class, joins]``."""
    results = list(pa.results.values())
    index = {r.node.unique_id: i for i, r in enumerate(results)}
    nodes: list[dict[str, Any]] = []
    edges: list[list[Any]] = []
    for i, r in enumerate(results):
        issues = r.analysis.issues if r.analysis else []
        tests: dict[str, int] = {}
        for t in r.tests:
            tests[t.verdict] = tests.get(t.verdict, 0) + 1
        n: dict[str, Any] = {
            "name": r.node.name, "type": _kind(r), "grain": r.grain, "origin": r.grain_origin, "status": r.status,
        }  # fmt: skip
        if r.node.materialized:
            n["mat"] = r.node.materialized
        if r.node.path:
            n["path"] = r.node.path
        fan = sum(1 for j in r.joins if j.cardinality in FANOUT and j.intent != "matches")  # not the intended ones
        unk = sum(1 for j in r.joins if j.cardinality == "unknown")
        dbl = sum(1 for x in issues if x.code == "fanout-aggregate")
        bad = sum(1 for d in r.declared if d.verdict in ("coarser", "narrower", "unproven"))
        n.update(
            {key: val for key, val in (("fanout", fan), ("unknown", unk), ("double", dbl), ("misdeclared", bad)) if val}
        )
        if tests:
            n["tests"] = tests
        nodes.append(n)
        for dep in r.node.depends_on:
            j = index.get(dep)
            if j is None:
                continue
            js = edge_joins(r, dep)
            edges.append([j, i, edge_class(js), [[x["line"], x["cardinality"], x["side"]] for x in js]])
    return {
        "project": pa.manifest.project_name, "adapter": pa.manifest.adapter_type, "summary": pa.summary(),
        "nodes": nodes, "edges": edges,
    }  # fmt: skip


def node_detail(r: ModelResult) -> dict[str, Any]:
    """Everything the lineage side panel shows for one node."""
    d: dict[str, Any] = {
        "id": r.node.unique_id, "name": r.node.name, "relation": r.node.catalog_name, "status": r.status,
        "grain": r.grain, "inferred": r.inferred.describe(), "origin": r.grain_origin,
        "keys": [key_to_dict(k) for k in r.known.keys], "columns": len(r.known.columns),
        "tests": [t.to_dict() for t in r.tests], "declared": [x.to_dict() for x in r.declared],
        "joins": [{"line": j.line, "kind": j.kind, "cardinality": j.cardinality, "message": j.message, "severity": j.severity,
                   "intent": j.intent}
                  for j in r.joins],
        "issues": [{"code": i.code, "line": i.line, "message": i.message, "severity": i.severity}
                   for i in (r.analysis.issues if r.analysis else []) if i.code == "fanout-aggregate"],
        "notes": list(r.notes), "per_run_only": r.per_run_only,
    }  # fmt: skip
    if r.error:
        d["error"] = r.error
    if r.sql:
        d["sql"] = r.sql
        d["sql_origin"] = r.sql_origin
    return d


def _dump(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def write_site_data(pa: ProjectAnalysis, outdir: str, *, title: str | None = None, source: str | None = None,
                    license: str | None = None, focus: str | None = None, shard_bytes: int = 400_000,
                    compress: bool = True) -> dict[str, Any]:  # fmt: skip
    """Write ``graph.json``, ``catalog.json`` (the grain of every node, for re-analysing a model's SQL
    in the editor) and ``detail-N.json`` shards under ``outdir``.

    With ``compress`` each file is gzipped (``.json.gz``) and inflated in the browser.
    Returns the entry describing the project for the site's ``index.json``.
    """
    os.makedirs(outdir, exist_ok=True)
    for old in os.listdir(outdir):
        if old.endswith((".json", ".json.gz")):
            os.remove(os.path.join(outdir, old))
    ext = ".json.gz" if compress else ".json"

    def write(name: str, obj: Any) -> int:
        data = _dump(obj)
        with open(os.path.join(outdir, name + ext), "wb") as f:
            f.write(gzip.compress(data, 9, mtime=0) if compress else data)
        return len(data)

    graph = project_lineage(pa)
    shard: list[dict[str, Any]] = []
    size = 0
    shards = 0
    for i, r in enumerate(pa.results.values()):
        d = node_detail(r)
        d["i"] = i
        graph["nodes"][i]["s"] = shards
        shard.append(d)
        size += len(d.get("sql") or "") + 600
        if size >= shard_bytes:
            write(f"detail-{shards}", shard)
            shard, size, shards = [], 0, shards + 1
    if shard:
        write(f"detail-{shards}", shard)
        shards += 1
    graph["shards"] = shards
    write("graph", graph)
    # one [relation name, catalog spec] per node, aligned with graph.nodes
    write("catalog", [[r.node.catalog_name, r.known.to_spec()] for r in pa.results.values()])
    s = graph["summary"]
    entry = {
        "title": title or pa.manifest.project_name, "project": pa.manifest.project_name, "adapter": pa.manifest.adapter_type,
        "nodes": len(graph["nodes"]), "edges": len(graph["edges"]), "shards": shards, "compressed": compress, "summary": s,
    }  # fmt: skip
    entry.update({k: v for k, v in (("source", source), ("license", license), ("focus", focus)) if v})
    return entry
