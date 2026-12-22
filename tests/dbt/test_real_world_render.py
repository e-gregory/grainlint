"""Regressions found by running grainlint on public dbt projects (Stellar, Cal-ITP, Spellbook, NBA).

Each test reproduces, in miniature, a pattern that made a real project fail to render or
misreport its findings.
"""

from __future__ import annotations

import pytest

from grainlint.dbt import analyze_manifest
from grainlint.dbt.manifest import load_manifest
from grainlint.dbt.render import Renderer
from grainlint.report import project_markdown, project_text

from .mini import Mini

pytestmark = pytest.mark.dbt


def one_line(s: str) -> str:
    return " ".join(s.split())


# ---------------------------------------------------------------- source() with keyword arguments (Spellbook)


def test_source_accepts_keyword_arguments():
    m = Mini()
    m.source("prices", "usd", ["minute", "price"])
    m.model("m", "select * from {{ source('prices', 'usd', database='delta_prod') }}", compiled=False)
    pa = analyze_manifest(m.data)
    r = pa.by_name("m")
    assert r.status == "ok", r.error
    assert '"raw"."prices"."usd"' in r.sql


# ---------------------------------------------------------------- vars with Jinja (Stellar, Cal-ITP)


def test_jinja_inside_a_project_var_is_rendered(tmp_path):
    (tmp_path / "dbt_project.yml").write_text(
        "name: p\nvars:\n  start: \"{{ env_var('START_DATE', '2024-01-01') }}\"\n  window: [\"{{ 1 + 2 }}\", plain]\n"
    )
    m = Mini()
    m.model("m", "select * from t where d >= '{{ var(\"start\") }}' and w in ({{ var('window') | join(',') }})",
            compiled=False)  # fmt: skip
    pa = analyze_manifest(load_manifest(m.data, str(tmp_path)), env_vars={})
    r = pa.by_name("m")
    assert r.status == "ok", r.error
    assert "{{" not in r.sql
    assert "d >= '2024-01-01'" in r.sql
    assert "w in (3,plain)" in r.sql


def test_env_var_inside_a_project_var_reads_the_environment():
    r = Renderer({}, project_name="p", adapter_type="bigquery", vars={"s": "{{ env_var('S', 'x') }}"},
                 env_vars={"S": "2025-06-01"})  # fmt: skip
    assert r.render("{{ var('s') }}") == "2025-06-01"


def test_a_var_that_cannot_be_rendered_stays_as_written():
    r = Renderer({}, project_name="p", vars={"bad": "{{ undefined_macro() }}"})
    assert r.render("{{ var('bad') }}") == "{{ undefined_macro() }}"


# ---------------------------------------------------------------- macros named _like_this (Cal-ITP)


def test_macros_whose_name_starts_with_an_underscore_can_be_called():
    m = Mini()
    m.macro("_as_helper", "{% macro _as_helper(c) %}cast({{ c }} as varchar){% endmacro %}")
    m.macro("as_text", "{% macro as_text(c) %}{{ _as_helper(c) }}{% endmacro %}")
    r = Renderer(m.data["macros"], project_name="p", adapter_type="duckdb")
    assert (
        r.render("select {{ as_text('x') }}, {{ _as_helper('y') }}") == "select cast(x as varchar), cast(y as varchar)"
    )


# ---------------------------------------------------------------- package models (dbt_project_evaluator)


def test_a_package_model_calls_its_own_package_macros_without_a_prefix():
    m = Mini()
    m.macro("filter_exceptions", "{% macro filter_exceptions() %}where not excluded{% endmacro %}", package="evaluator")
    uid = m.model("fct_x", "select id from t {{ filter_exceptions() }}", compiled=False)
    m.data["nodes"][uid]["package_name"] = "evaluator"
    pa = analyze_manifest(m.data)
    r = pa.by_name("fct_x")
    assert r.status == "ok", r.error
    assert r.sql is not None
    assert one_line(r.sql) == "select id from t where not excluded"


# ---------------------------------------------------------------- macros that ask the database (Cal-ITP, Flipside)


def test_get_columns_in_relation_uses_the_documented_columns():
    m = Mini()
    m.model("up", "select 1 as a, 2 as b", columns=["a", "b"])
    m.macro("cols_of", "{% macro cols_of(rel) %}{% for c in adapter.get_columns_in_relation(rel) %}"
                       "cast({{ c.name }} as varchar) as {{ c.column }}{{ ',' if not loop.last }}{% endfor %}"
                       "{% endmacro %}")  # fmt: skip
    m.model("m", "select {{ cols_of(ref('up')) }} from {{ ref('up') }}", deps=["up"], compiled=False)
    pa = analyze_manifest(m.data)
    r = pa.by_name("m")
    assert r.status == "ok", r.error
    assert "cast(a as varchar) as a,cast(b as varchar) as b" in r.sql


def test_sql_left_incomplete_by_a_database_lookup_is_reported_as_needing_a_database():
    m = Mini()
    m.model("up", "select 1 as a")  # no documented columns: the lookup comes back empty
    m.macro("cols_of", "{% macro cols_of(rel) %}{% for c in adapter.get_columns_in_relation(rel) %}"
                       "cast({{ c.name }} as varchar){% endfor %}{% endmacro %}")  # fmt: skip
    m.model("m", "select cast({{ cols_of(ref('up')) }} as string) from {{ ref('up') }}", deps=["up"], compiled=False)
    m.model("n", "select from from from", compiled=False)  # plain bad SQL stays a parse error
    pa = analyze_manifest(m.data)
    r = pa.by_name("m")
    assert r.status == "needs-database"
    assert "get_columns_in_relation" in r.error
    assert "dbt compile" in r.error
    assert pa.by_name("n").status == "parse-error"
    assert pa.summary()["status"] == {"ok": 1, "needs-database": 1, "parse-error": 1}


def test_run_query_that_renders_an_empty_value_is_reported_as_needing_a_database():
    m = Mini()
    m.model("m", "{% set r = run_query('select max(d) from t') %}"
                 "select * from t where d >= {{ r.columns[0].values()[0] if r else '' }}", compiled=False)  # fmt: skip
    pa = analyze_manifest(m.data)
    assert pa.by_name("m").status == "needs-database"


# ---------------------------------------------------------------- disabled tests (Cal-ITP)


def _with_disabled_unique_test() -> Mini:
    m = Mini()
    m.model("a", "select id, v from t")
    m.model("b", "select a.id, sum(a.v) as v from {{ ref('a') }} a group by a.id", deps=["a"])
    uid = m.unique("a", "id")
    node = m.data["nodes"].pop(uid)
    node["config"]["enabled"] = False
    m.data["disabled"] = {uid: [node]}
    return m


def test_disabled_tests_are_not_facts_but_are_counted_and_warned_about():
    pa = analyze_manifest(_with_disabled_unique_test().data)
    assert pa.by_name("a").known.keys == ()
    assert pa.summary()["unique_tests_disabled"] == 1
    assert "1 uniqueness test(s) are disabled" in project_text(pa)
    assert "--use-disabled-tests" in project_markdown(pa)


def test_use_disabled_tests_treats_them_as_facts():
    pa = analyze_manifest(_with_disabled_unique_test().data, use_disabled_tests=True)
    assert pa.by_name("a").known.keys
    assert pa.summary()["unique_tests_disabled"] == 0
    assert "disabled" not in project_text(pa)


def test_a_project_without_disabled_tests_has_no_warning():
    m = Mini()
    m.model("a", "select 1 as id")
    m.unique("a", "id")
    pa = analyze_manifest(m.data)
    assert pa.summary()["unique_tests_disabled"] == 0
    assert "warning" not in project_text(pa)


# ---------------------------------------------------------------- uniqueness test variants (Stellar)


def test_an_incremental_variant_of_the_combination_test_is_not_a_fact():
    # Stellar's incremental_unique_combination_of_columns checks only recent rows
    m = Mini()
    m.model("a", "select id, d from t")
    m.test("a", "incremental_unique_combination_of_columns", kwargs={"combination_of_columns": ["id", "d"]})
    m.combo("a", ["id"])
    pa = analyze_manifest(m.data)
    assert [sorted(k.cols) for k in pa.by_name("a").known.keys] == [["id"]]


# ---------------------------------------------------------------- report counts (NBA)


def test_summary_fan_out_count_matches_the_fan_out_listing():
    m = Mini()
    m.model("a", "select id from t group by id")
    m.model("b", "select id, x from u group by id, x")
    m.model("c", "select a.id, b.x from {{ ref('a') }} a join {{ ref('b') }} b on a.id = b.id "
                 "cross join {{ ref('a') }} a2", deps=["a", "b"], compiled=False)  # fmt: skip
    pa = analyze_manifest(m.data)
    text = project_text(pa)
    cards = pa.summary()["join_cardinality"]
    assert cards.get("cross") == 1
    assert len(pa.fanout_joins()) == 1
    assert "1 fan-out, 1 cross," in text


# ---------------------------------------------------------------- nullable merge keys (Stellar trust_lines_current)


def _concat_key_model(not_null: bool, strategy: str | None = "merge") -> Mini:
    m = Mini(adapter="bigquery")
    m.source("raw", "trust_lines", ["account_id", "asset_code", "ledger"])
    cfg = {"unique_key": "unique_id"}
    if strategy:
        cfg["incremental_strategy"] = strategy
    m.model("trust_lines_current",
            "select concat(account_id, '-', asset_code) as unique_id, account_id, asset_code from ("
            "select *, row_number() over (partition by account_id, asset_code order by ledger desc) as rn "
            "from {{ source('raw', 'trust_lines') }}) where rn = 1",
            materialized="incremental", config=cfg, compiled=False)  # fmt: skip
    if not_null:
        m.not_null("trust_lines_current", "unique_id")
    return m


def test_a_merge_key_built_by_concat_of_nullable_parts_is_flagged():
    pa = analyze_manifest(_concat_key_model(not_null=False).data)
    d = pa.by_name("trust_lines_current").declared[0]
    assert d.verdict == "nullable", d
    assert "MERGE never matches a NULL key" in d.detail
    assert (pa.by_name("trust_lines_current"), d) in pa.declared_issues()


def test_a_not_null_test_on_the_merge_key_clears_the_finding():
    d = analyze_manifest(_concat_key_model(not_null=True).data).by_name("trust_lines_current").declared[0]
    assert d.verdict == "proven", d


def test_an_ordinary_unproven_merge_key_is_not_reported_as_nullable():
    m = Mini()
    m.source("raw", "events", ["tx_hash", "evt_index"])
    m.model("e", "select tx_hash, evt_index from {{ source('raw', 'events') }}", materialized="incremental",
            config={"unique_key": ["tx_hash", "evt_index"], "incremental_strategy": "merge"}, compiled=False)  # fmt: skip
    d = analyze_manifest(m.data).by_name("e").declared[0]
    assert d.verdict != "nullable"
