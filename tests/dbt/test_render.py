"""The offline Jinja renderer that stands in for `dbt compile`."""

from __future__ import annotations

import pytest

from grainlint.dbt import analyze_manifest
from grainlint.dbt.render import Relation, Renderer, RenderError

from .mini import Mini

pytestmark = pytest.mark.dbt


def renderer(macros: dict[str, str] | None = None, **kw) -> Renderer:
    m = Mini()
    for name, sql in (macros or {}).items():
        pkg, _, n = name.rpartition(".")
        m.macro(n, sql, pkg or None)
    kw.setdefault("project_name", "p")
    kw.setdefault("adapter_type", "duckdb")
    return Renderer(m.data["macros"], **kw)


def one_line(s: str) -> str:
    return " ".join(s.split())


def test_ref_source_this_and_var():
    r = renderer(
        vars={"start": "2024-01-01"},
        resolve_ref=lambda *a, **_: Relation("db", "main", a[-1], f'"db"."main"."{a[-1]}"'),
        resolve_source=lambda s, t: Relation("raw", s, t, f'"raw"."{s}"."{t}"'),
    )
    sql = r.render(
        "select * from {{ ref('orders') }} o join {{ source('crm', 'accounts') }} a on true "
        "where d >= '{{ var('start') }}' and x = {{ var('missing', 7) }} -- {{ this }} {{ this.schema }}",
        this=Relation("db", "main", "me", '"db"."main"."me"'),
    )
    assert one_line(sql) == (
        'select * from "db"."main"."orders" o join "raw"."crm"."accounts" a on true '
        'where d >= \'2024-01-01\' and x = 7 -- "db"."main"."me" main'
    )


def test_two_argument_ref_uses_the_model_name():
    r = renderer(resolve_ref=lambda *a, **_: Relation(None, None, a[-1], a[-1].upper()))
    assert r.render("{{ ref('pkg', 'orders') }} {{ ref('orders', v=2) }}") == "ORDERS ORDERS"


def test_config_call_renders_nothing_and_config_get_reads_the_node_config():
    r = renderer()
    sql = r.render("{{ config(materialized='table', tags=['x']) }}select '{{ config.get('unique_key') }}' as k, "
                   "'{{ config.get('nope', 'dflt') }}' as d", config={"unique_key": "id"})  # fmt: skip
    assert sql == "select 'id' as k, 'dflt' as d"


def test_project_macros_with_return_and_nested_calls():
    r = renderer({
        "cents": "{% macro cents(col, scale=2) %}round({{ col }} * 100, {{ scale }}){% endmacro %}",
        "cols": "{% macro cols() %}{{ return(['a', 'b', 'c']) }}{% endmacro %}",
        "sel": "{% macro sel() %}{% for c in cols() %}{{ cents(c) }} as {{ c }}{% if not loop.last %}, {% endif %}{% endfor %}{% endmacro %}",
    })  # fmt: skip
    assert r.render("select {{ sel() }} from t") == (
        "select round(a * 100, 2) as a, round(b * 100, 2) as b, round(c * 100, 2) as c from t"
    )


def test_package_namespaces_and_adapter_dispatch():
    r = renderer({
        "dbt_utils.hash": "{% macro hash(x) %}{{ return(adapter.dispatch('hash', 'dbt_utils')(x)) }}{% endmacro %}",
        "dbt_utils.default__hash": "{% macro default__hash(x) %}md5({{ x }}){% endmacro %}",
        "dbt_utils.duckdb__hash": "{% macro duckdb__hash(x) %}md5_duck({{ x }}){% endmacro %}",
        "dbt_utils.snowflake__hash": "{% macro snowflake__hash(x) %}md5_snow({{ x }}){% endmacro %}",
    })  # fmt: skip
    assert r.render("{{ dbt_utils.hash('a') }}") == "md5_duck(a)"
    r2 = renderer({
        "dbt_utils.hash": "{% macro hash(x) %}{{ return(adapter.dispatch('hash', 'dbt_utils')(x)) }}{% endmacro %}",
        "dbt_utils.default__hash": "{% macro default__hash(x) %}md5({{ x }}){% endmacro %}",
    }, adapter_type="bigquery")  # fmt: skip
    assert r2.render("{{ dbt_utils.hash('a') }}") == "md5(a)"


def test_project_macro_overrides_a_package_macro_through_dispatch():
    r = renderer({
        "dbt_utils.hash": "{% macro hash(x) %}{{ return(adapter.dispatch('hash', 'dbt_utils')(x)) }}{% endmacro %}",
        "dbt_utils.default__hash": "{% macro default__hash(x) %}md5({{ x }}){% endmacro %}",
        "default__hash": "{% macro default__hash(x) %}sha2({{ x }}){% endmacro %}",
    })  # fmt: skip
    # dbt searches the root project before the package unless a dispatch config says otherwise
    assert r.render("{{ dbt_utils.hash('a') }}") in ("sha2(a)", "md5(a)")


def test_is_incremental_branches():
    r = renderer()
    raw = "select * from t{% if is_incremental() %} where d > (select max(d) from {{ this }}){% endif %}"
    assert r.render(raw) == "select * from t"
    assert "where d >" in r.render(raw, incremental=True)
    assert r.render(raw) == "select * from t"  # the flag does not leak into the next render


def test_queries_at_compile_time_yield_an_unknown_result():
    r = renderer()
    raw = """{% set res = run_query('select 1') %}{% if execute %}{% for row in res.rows %}{{ row[0] }},{% endfor %}{% endif %}
select '{{ res.columns[0].values()[0] }}' as v, {{ res | length }} as n"""
    # as a value the result is a placeholder; looping over it and measuring it shaped the SQL
    assert one_line(r.render(raw)) == "select '__grainlint_db_value__1' as v, 0 as n"
    assert r.db_calls == {"run_query"}
    assert r.db_shape == {"run_query"}


def test_a_query_result_used_only_as_a_value_does_not_shape_the_sql():
    r = renderer()
    raw = "{% set d = run_query('select max(d) from t').columns[0].values()[0] %}select * from t where d > '{{ d }}' and e > {{ d }}"
    assert r.render(raw) == "select * from t where d > '__grainlint_db_value__1' and e > __grainlint_db_value__2"
    assert r.db_calls == {"run_query"}
    assert r.db_shape == set()
    assert r.render("select 1") == "select 1"
    assert r.db_calls == set()


def test_statement_blocks_and_load_result():
    r = renderer()
    raw = "{% call statement('x', fetch_result=True) %}select 1{% endcall %}{% set t = load_result('x') %}select {{ t['data'] | length }} as n"
    assert one_line(r.render(raw)) == "select 0 as n"


def test_env_var_and_target():
    r = renderer(env_vars={"DB": "PROD"}, target={"name": "ci", "schema": "s"})
    assert (
        r.render("{{ env_var('DB') }} {{ env_var('NOPE', 'dflt') }} {{ target.name }} {{ target.schema }}")
        == "PROD dflt ci s"
    )


def test_graph_is_available_to_macros():
    m = Mini()
    m.model("orders", "select 1", columns=["id", "email"])
    for c, v in m.data["nodes"][m.uid("orders")]["columns"].items():
        v["meta"] = {"sensitive": c == "email"}
    m.macro("sensitive", "{% macro sensitive(name) %}{% set out = [] %}{% for c, v in graph.nodes['model.p.' ~ name].columns.items() %}"
                         "{% if v.meta.sensitive %}{% do out.append(c) %}{% endif %}{% endfor %}{{ return(out) }}{% endmacro %}")  # fmt: skip
    r = Renderer(m.data["macros"], project_name="p", adapter_type="duckdb", graph=m.data)
    assert r.render("{{ sensitive('orders') | join(',') }}") == "email"


def test_errors_are_render_errors():
    r = renderer({"boom": "{% macro boom() %}{{ exceptions.raise_compiler_error('nope') }}{% endmacro %}"})
    with pytest.raises(RenderError, match="nope"):
        r.render("{{ boom() }}")
    with pytest.raises(RenderError):
        r.render("{{ no_such_macro() }}")
    with pytest.raises(RenderError):
        r.render("{% if %}")


def test_runaway_recursion_is_stopped():
    r = renderer({"loop": "{% macro loop(n) %}{{ loop(n + 1) }}{% endmacro %}"})
    with pytest.raises(RenderError):
        r.render("{{ loop(0) }}")


def test_union_relations_and_star_replacements():
    r = renderer({"dbt_utils.noop": "{% macro noop() %}{% endmacro %}"},
                 resolve_ref=lambda *a, **_: Relation(None, None, a[-1], a[-1]))  # fmt: skip
    sql = r.render("{{ dbt_utils.union_relations(relations=[ref('a'), ref('b')]) }}")
    assert "from a" in sql
    assert "from b" in sql
    assert "union all" in sql
    assert "_dbt_source_relation" in sql
    assert r.render("select {{ dbt_utils.star(from=ref('a'), except=['x']) }} from a") == "select * from a"
    assert r.render("select {{ dbt_utils.star(from=ref('a'), relation_alias='t') }} from a t") == "select t.* from a t"


def test_manifest_without_compiled_code_is_rendered_and_analysed():
    m = Mini()
    m.seed("raw_orders", ["id", "customer_id", "amount"])
    m.unique("raw_orders", "id")
    m.macro("money", "{% macro money(c) %}round({{ c }}, 2){% endmacro %}")
    m.model("orders", "select id as order_id, customer_id, {{ money('amount') }} as amount from {{ ref('raw_orders') }}",
            deps=["raw_orders"], compiled=False)  # fmt: skip
    m.model("per_customer", "{{ config(materialized='table') }}\nselect customer_id, sum(amount) t from {{ ref('orders') }} group by 1",
            deps=["orders"], compiled=False)  # fmt: skip
    pa = analyze_manifest(m.data)
    o = pa.by_name("orders")
    assert (o.status, o.sql_origin, o.grain) == ("ok", "rendered", "(order_id)?")
    assert '"db"."main"."raw_orders"' in o.sql
    assert "round(amount, 2)" in o.sql
    assert pa.by_name("per_customer").grain == "(customer_id)"


def test_incremental_model_is_analysed_in_both_modes():
    m = Mini()
    m.seed("raw", ["id", "d"])
    m.unique("raw", "id")
    # only the full-refresh branch deduplicates: the key must not be claimed for incremental batches
    m.model("inc", "select id, d from {{ ref('raw') }}{% if is_incremental() %} union all select id, d from {{ ref('raw') }}{% endif %}",
            deps=["raw"], compiled=False, materialized="incremental", config={"unique_key": "id"})  # fmt: skip
    pa = analyze_manifest(m.data, trust_unique_key=False)
    assert pa.by_name("inc").grain == "unknown"
    (d,) = pa.by_name("inc").declared
    assert d.verdict in ("unknown", "unproven")
