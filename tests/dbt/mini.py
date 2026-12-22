"""Build small manifest dicts by hand, so dbt-layer tests do not need dbt."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence


class Mini:
    def __init__(self, adapter: str = "duckdb", project: str = "p"):
        self.project = project
        self.data: dict[str, Any] = {
            "metadata": {"adapter_type": adapter, "project_name": project, "dbt_version": "1.9.0"},
            "nodes": {}, "sources": {}, "macros": {},
        }  # fmt: skip

    # -- nodes ---------------------------------------------------------------
    def model(self, name: str, sql: str, *, deps: Sequence[str] = (), compiled: bool = True, materialized: str = "table",
              config: dict | None = None, columns: Sequence[str] = (), meta: dict | None = None, kind: str = "model",
              constraints: list | None = None) -> str:  # fmt: skip
        uid = f"{kind}.{self.project}.{name}"
        cfg = {"materialized": materialized, **(config or {})}
        self.data["nodes"][uid] = {
            "unique_id": uid, "name": name, "resource_type": kind, "package_name": self.project,
            "relation_name": None if materialized == "ephemeral" else f'"db"."main"."{name}"',
            "database": "db", "schema": "main", "alias": name,
            "raw_code": sql, "compiled_code": sql if compiled else None, "language": "sql", "config": cfg,
            "depends_on": {"nodes": [self.uid(d) for d in deps]}, "columns": {c: {"name": c} for c in columns},
            "original_file_path": f"models/{name}.sql", "meta": meta or {}, "constraints": constraints or [],
        }  # fmt: skip
        return uid

    def seed(self, name: str, columns: list[str]) -> str:
        uid = f"seed.{self.project}.{name}"
        self.data["nodes"][uid] = {
            "unique_id": uid, "name": name, "resource_type": "seed", "package_name": self.project,
            "relation_name": f'"db"."main"."{name}"', "database": "db", "schema": "main", "alias": name,
            "config": {"materialized": "seed"}, "depends_on": {"nodes": []}, "columns": {c: {"name": c} for c in columns},
        }  # fmt: skip
        return uid

    def source(self, src: str, table: str, columns: Sequence[str] = ()) -> str:
        uid = f"source.{self.project}.{src}.{table}"
        self.data["sources"][uid] = {
            "unique_id": uid, "source_name": src, "name": table, "identifier": table, "package_name": self.project,
            "relation_name": f'"raw"."{src}"."{table}"', "database": "raw", "schema": src,
            "columns": {c: {"name": c} for c in columns},
        }  # fmt: skip
        return uid

    def uid(self, name: str) -> str:
        for u, n in list(self.data["nodes"].items()) + list(self.data["sources"].items()):
            if n["name"] == name or u == name:
                return u
        raise KeyError(name)

    # -- tests ---------------------------------------------------------------
    def test(self, on: str, name: str, *, column: str | None = None, kwargs: dict | None = None, namespace: str | None = None,
             config: dict | None = None) -> str:  # fmt: skip
        target = self.uid(on)
        kw = dict(kwargs or {})
        if column:
            kw["column_name"] = column
        uid = f"test.{self.project}.{name}_{on}_{column or '_'.join(map(str, kw.values()))}.{len(self.data['nodes'])}"
        self.data["nodes"][uid] = {
            "unique_id": uid, "name": uid.split(".")[2], "resource_type": "test", "package_name": self.project,
            "test_metadata": {"name": name, "namespace": namespace, "kwargs": kw}, "column_name": column,
            "attached_node": target, "depends_on": {"nodes": [target]}, "config": {"severity": "error", **(config or {})},
        }  # fmt: skip
        return uid

    def unique(self, on: str, column: str, **config: Any) -> str:
        return self.test(on, "unique", column=column, config=config)

    def not_null(self, on: str, column: str, **config: Any) -> str:
        return self.test(on, "not_null", column=column, config=config)

    def combo(self, on: str, columns: list[str], **config: Any) -> str:
        return self.test(on, "unique_combination_of_columns", kwargs={"combination_of_columns": columns},
                         namespace="dbt_utils", config=config)  # fmt: skip

    def macro(self, name: str, sql: str, package: str | None = None) -> None:
        pkg = package or self.project
        self.data["macros"][f"macro.{pkg}.{name}"] = {"name": name, "package_name": pkg, "macro_sql": sql}
