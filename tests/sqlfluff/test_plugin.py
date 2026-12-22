"""The SQLFluff plugin, exercised through SQLFluff's own Linter and CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest

sqlfluff = pytest.importorskip("sqlfluff")

from sqlfluff.core import FluffConfig, Linter  # noqa: E402 - after importorskip

from tests.conftest import SHOP  # noqa: E402 - after importorskip
from tests.dbt.mini import Mini  # noqa: E402 - after importorskip

GL = "GL01,GL02,GL03,GL04,GL05,GL06"

SQL = """with per_customer as (
    select
        o.customer_id,
        sum(o.amount) as revenue
    from orders as o
    inner join order_items as i on o.order_id = i.order_id
    group by 1
),

latest as (
    select * from events
    qualify row_number() over (partition by user_id order by ts desc) = 1
)

select
    c.customer_id,
    p.revenue,
    l.type
from customers as c
left join per_customer as p on c.customer_id = p.customer_id
left join latest as l on c.customer_id = l.user_id
left join mystery as m on c.customer_id = m.customer_id
"""


@pytest.fixture
def catalog(tmp_path):
    p = tmp_path / "catalog.json"
    p.write_text(json.dumps(SHOP))
    return str(p)


def lint(sql: str, catalog: str | None = None, dialect: str = "snowflake", rules: str = GL, **rule_cfg: Any):
    cfg: dict = {"core": {"dialect": dialect, "rules": rules, "warnings": "GL01,GL04,GL06"}, "rules": dict(rule_cfg)}
    if catalog:
        cfg["rules"]["grainlint_catalog"] = catalog
    config = FluffConfig(configs=cfg)
    return Linter(config=config).lint_string(sql)


def viol(result) -> list:
    """All violations, warning-level ones included, in file order."""
    return sorted(result.get_violations(filter_warning=False), key=lambda v: (v.line_no, v.line_pos, v.rule_code()))


def found(result) -> list[tuple]:
    return [(v.rule_code(), v.line_no, v.line_pos) for v in viol(result)]


def test_plugin_is_registered_with_sqlfluff():
    from sqlfluff.core.plugin.host import get_plugin_manager

    assert any("grainlint" in str(name) for name, _ in get_plugin_manager().list_name_plugin())
    codes = {r.code for r in Linter(config=FluffConfig(overrides={"dialect": "ansi"})).get_rulepack().rules}
    assert {"GL01", "GL02", "GL03", "GL04", "GL05", "GL06"} <= codes


def test_all_rules_report_at_the_right_positions(catalog):
    r = lint(SQL, catalog)
    assert found(r) == [
        ("GL01", 1, 6),    # CTE name `per_customer`
        ("GL05", 4, 9),    # sum(o.amount)
        ("GL02", 6, 5),    # inner join order_items
        ("GL01", 10, 1),   # CTE name `latest`
        ("GL01", 15, 1),   # final select
        ("GL04", 20, 1),
        ("GL04", 21, 1),
        ("GL03", 22, 1),
    ]  # fmt: skip
    desc = {v.rule_code() + str(v.line_no): v.desc() for v in viol(r)}
    assert desc["GL011"] == "Grain of per_customer: (customer_id)  [GROUP BY]"
    assert desc["GL0110"] == "Grain of latest: (user_id)  [ROW_NUMBER]"
    assert desc["GL0115"] == "Grain: unknown (no unique key can be proven)"
    assert desc["GL026"].startswith("Fan-out join: i (order_items) is not unique on (i.order_id)")
    assert desc["GL0322"].startswith("Unknown-granularity join: no known unique key for m")
    assert desc["GL054"].startswith("SUM(o.amount) double counts")


def test_informational_rules_are_warnings_and_do_not_fail_the_run(catalog):
    r = lint("select customer_id, count(*) as n from orders group by 1\n", catalog)
    (v,) = viol(r)
    assert v.rule_code() == "GL01"
    assert v.warning
    assert v.desc() == "Grain: (customer_id)  [GROUP BY]"
    risky = [v for v in viol(lint(SQL, catalog)) if not v.warning]
    assert sorted(v.rule_code() for v in risky) == ["GL02", "GL03", "GL05"]


def test_rules_can_be_selected_individually(catalog):
    assert {c for c, *_ in found(lint(SQL, catalog, rules="GL02"))} == {"GL02"}
    assert {c for c, *_ in found(lint(SQL, catalog, rules="grainlint.risk"))} == {"GL02", "GL03", "GL05"}
    assert {c for c, *_ in found(lint(SQL, catalog, rules="grainlint.info"))} == {"GL01", "GL04"}


def test_noqa_suppresses_a_finding(catalog):
    sql = SQL.replace("on o.order_id = i.order_id", "on o.order_id = i.order_id  -- noqa: GL02")
    assert "GL02" not in {c for c, *_ in found(lint(sql, catalog))}


def test_without_a_catalog_only_structural_grain_is_known():
    r = lint("select a, count(*) as n from t group by a\n")
    assert [(v.rule_code(), v.desc()) for v in viol(r)] == [("GL01", "Grain: (a)  [GROUP BY]")]
    r = lint("select t.a, u.b from t inner join u on t.id = u.id\n")
    assert [c for c, *_ in found(r)] == ["GL01", "GL03"]


def test_report_unknown_grain_can_be_turned_off(catalog):
    cfg: dict[str, Any] = {"grainlint.grain": {"report_unknown_grain": False}}
    r = lint("select status, amount from orders\n", catalog, **cfg)
    assert found(r) == []
    assert found(lint("select status, amount from orders\n", catalog)) == [("GL01", 1, 1)]


def test_subqueries_are_annotated_on_request(catalog):
    sql = "select t.customer_id from (select customer_id, count(*) as n from orders group by 1) as t\n"
    assert len(found(lint(sql, catalog))) == 1
    cfg: dict[str, Any] = {"grainlint.grain": {"report_subqueries": True}}
    r = lint(sql, catalog, **cfg)
    assert [(c, p) for c, _, p in found(r)] == [("GL01", 1), ("GL01", 28)]


def test_strict_mode(catalog):
    sql = "select md5(order_id) as k, amount from orders\n"
    assert "Grain: (k)" in viol(lint(sql, catalog))[0].desc()
    assert "unknown" in viol(lint(sql, catalog, grainlint_strict=True))[0].desc()


def test_jinja_templated_source_maps_back_to_source_positions(catalog):
    sql = (
        "{% set cols = ['status', 'amount'] %}\n"
        "{{ config(materialized='table') }}\n"
        "select\n"
        "    o.order_id,\n"
        "    {% for c in cols %}o.{{ c }},\n"
        "    {% endfor %}p.payment_id\n"
        "from {{ ref('orders') }} as o\n"
        "left join {{ ref('payments') }} as p on o.order_id = p.order_id\n"
    )
    r = lint(sql, catalog)
    assert found(r) == [("GL01", 3, 1), ("GL02", 8, 1)]
    assert viol(r)[0].desc().startswith("Grain: (order_id, payment_id) | (payment_id)?")


@pytest.mark.parametrize("dialect,sql,grain", [
    ("bigquery", "select user_id, ts from `proj.ds.events` qualify row_number() over (partition by user_id order by ts desc) = 1\n", "(user_id)"),
    ("postgres", "select distinct on (user_id) user_id, ts from events order by user_id, ts desc\n", "(user_id)"),
    ("duckdb", "select user_id, count(*) as n from events group by all\n", "(user_id)"),
    ("tsql", "select top 1 user_id from events order by ts desc\n", "(single row)"),
    ("ansi", "select user_id, max(ts) as ts from events group by user_id\n", "(user_id)"),
    ("sparksql", "select user_id, collect_list(type) as types from events group by user_id\n", "(user_id)"),
])  # fmt: skip
def test_dialects(dialect, sql, grain):
    r = lint(sql, dialect=dialect)
    msgs = [v.desc() for v in viol(r) if v.rule_code() == "GL01"]
    assert msgs
    assert msgs[0].startswith(f"Grain: {grain}")


def test_unparsable_sql_does_not_crash_the_linter(catalog):
    r = lint("select from where (\n", catalog)
    assert all(not v.rule_code().startswith("GL") for v in viol(r))


def test_multiple_statements(catalog):
    sql = "select customer_id from customers;\n\nselect status from orders;\n"
    assert [(c, line) for c, line, _ in found(lint(sql, catalog))] == [("GL01", 1), ("GL01", 3)]


def test_manifest_can_be_used_directly(tmp_path):
    m = Mini(adapter="snowflake")
    m.seed("raw_orders", ["id", "customer_id", "amount"])
    m.unique("raw_orders", "id")
    m.not_null("raw_orders", "id")
    m.model("orders", 'select id as order_id, customer_id, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.model(
        "per_customer", 'select customer_id, sum(amount) as total from "db"."main"."orders" group by 1', deps=["orders"]
    )
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(m.data))
    sql = "select o.order_id, c.total\nfrom {{ ref('orders') }} as o\nleft join {{ ref('per_customer') }} as c on o.customer_id = c.customer_id\n"
    r = lint(sql, grainlint_manifest=str(path))
    # the key survives the left join because per_customer is unique on customer_id: both facts are listed
    assert [v.desc() for v in viol(r)] == ["Grain: (order_id)  [GROUP BY, test:raw_orders(id)]"]
    # fully qualified names (what the dbt templater produces) resolve too
    sql2 = "select o.order_id from db.main.orders as o inner join db.main.raw_orders as r on o.order_id = r.id\n"
    r2 = lint(sql2, grainlint_manifest=str(path))
    assert [v.rule_code() for v in viol(r2)] == ["GL01", "GL04"]


def test_catalog_changes_are_picked_up(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"t": {"columns": ["a", "b"], "primary_key": ["a"]}}))
    sql = "select a, b from t\n"
    assert "Grain: (a)" in viol(lint(sql, str(p)))[0].desc()
    import os

    p.write_text(json.dumps({"t": {"columns": ["a", "b"], "primary_key": ["b"]}}))
    os.utime(p, (1, 2_000_000_000))
    assert "Grain: (b)" in viol(lint(sql, str(p)))[0].desc()


def test_sqlfluff_cli_end_to_end(tmp_path, catalog):
    (tmp_path / ".sqlfluff").write_text(
        f"[sqlfluff]\ndialect = snowflake\nrules = {GL}\n\n[sqlfluff:rules]\ngrainlint_catalog = {catalog}\n"
    )
    (tmp_path / "risky.sql").write_text(SQL)
    (tmp_path / "fine.sql").write_text("select customer_id, count(*) as n from orders group by 1\n")
    exe = [sys.executable, "-m", "sqlfluff"]
    ok = subprocess.run(
        [*exe, "lint", "fine.sql", "--format", "json"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr  # only a warning-level grain annotation
    (v,) = json.loads(ok.stdout)[0]["violations"]
    assert v["code"] == "GL01"
    assert v["warning"]
    assert v["description"] == "Grain: (customer_id)  [GROUP BY]"
    bad = subprocess.run(
        [*exe, "lint", "risky.sql", "--format", "json"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert bad.returncode == 1
    codes = [v["code"] for v in json.loads(bad.stdout)[0]["violations"]]
    assert codes == ["GL01", "GL05", "GL02", "GL01", "GL01", "GL04", "GL04", "GL03"]


def test_rule_documentation_is_complete():
    from grainlint.sqlfluff_plugin.rules import RULES

    for rule in RULES:
        doc = rule.__doc__
        assert "**Anti-pattern**" in doc
        assert "**Best practice**" in doc
        assert rule.name.startswith("grainlint.")
        assert "grainlint" in rule.groups


@pytest.mark.parametrize("grainlint_first", [True, False])
def test_default_config_does_not_depend_on_plugin_order(grainlint_first):
    """SQLFluff merges plugin defaults in hook-call order, which follows the order the installed
    packages are listed in. That once made GL01 an error on some CI machines and a warning on others."""
    import pluggy
    from sqlfluff.core.helpers.dict import nested_combine
    from sqlfluff.core.plugin import lib as core
    from sqlfluff.core.plugin import plugin_base_name
    from sqlfluff.core.plugin.hookspecs import PluginSpec

    from grainlint import sqlfluff_plugin

    pm = pluggy.PluginManager(plugin_base_name)
    pm.add_hookspecs(PluginSpec)
    for p in [sqlfluff_plugin, core] if grainlint_first else [core, sqlfluff_plugin]:
        pm.register(p)
    assert nested_combine(*pm.hook.load_default_config())["core"]["warnings"] == "GL01,GL04,GL06"
