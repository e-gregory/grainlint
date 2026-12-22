"""An answer the database never gave must not create facts.

``dbt parse`` leaves no compiled SQL, so grainlint renders the Jinja itself, with no database
behind ``run_query``, ``adapter.get_columns_in_relation`` or ``adapter.get_relation``.  These
tests pin down what happens to such an answer: pasted in as a value it is a constant nobody
knows; used to decide the shape of the SQL it makes the model ``needs-database``; and the
Fivetran staging macros have stand-ins that need no answer.

The original bug: ``fivetran_utils.fill_staging_columns`` rendered every staging column as
``cast(null as <type>)``, those constants collapsed the grain of every model downstream to
``(single row)``, and unique tests on models that fan out were reported as proven.
"""

from __future__ import annotations

import pytest

from grainlint.dbt import analyze_manifest

from .mini import Mini

pytestmark = pytest.mark.dbt

FILL = """{% macro fill_staging_columns(source_columns, staging_columns) %}
{%- set source_column_names = source_columns|map(attribute='name')|map('lower')|list -%}
{%- for column in staging_columns %}
  {%- if column.name|lower in source_column_names %}
    {{ column.name }} as {% if 'alias' in column %}{{ column.alias }}{% else %}{{ column.name }}{% endif %}
  {%- else %}
    cast(null as {{ column.datatype }}) as {% if 'alias' in column %}{{ column.alias }}{% else %}{{ column.name }}{% endif %}
  {%- endif %}{{ ',' if not loop.last }}
{%- endfor %}
{%- endmacro %}"""

COLUMNS = """{% macro get_charge_columns() %}{{ return([
  {"name": "id", "datatype": "varchar", "alias": "charge_id"},
  {"name": "customer_id", "datatype": "varchar"},
  {"name": "amount", "datatype": "int"},
  {"name": "group", "datatype": "varchar", "quote": true, "alias": "charge_group"}]) }}{% endmacro %}"""

STAGING = """with base as (select * from {{ ref('stg_charge_tmp') }}),
fields as (
  select {{ %s.fill_staging_columns(source_columns=adapter.get_columns_in_relation(ref('stg_charge_tmp')),
                                   staging_columns=get_charge_columns()) }}
  from base)
select *, row_number() over (partition by customer_id order by amount desc) = 1 as is_biggest from fields"""

REFUNDS = "select refund_id, charge_id, amount from {{ source('stripe', 'refund') }}"
# one row per refund: joining the charges must not make it "one row"
JOINED = """select r.refund_id, c.charge_id, c.customer_id
from {{ ref('refunds') }} r join {{ ref('stg_charge') }} c on c.charge_id = r.charge_id"""


def project(package: str) -> Mini:
    m = Mini()
    m.source("stripe", "charge")
    m.source("stripe", "refund")
    m.macro("fill_staging_columns", FILL, package=package)
    m.macro("get_charge_columns", COLUMNS)
    m.model("stg_charge_tmp", "select * from {{ source('stripe', 'charge') }}", compiled=False)
    m.model("stg_charge", STAGING % package, deps=["stg_charge_tmp"], compiled=False)
    m.model("refunds", REFUNDS, compiled=False)
    m.model("joined", JOINED, deps=["refunds", "stg_charge"], compiled=False)
    m.unique("joined", "charge_id")
    return m


def test_a_macro_that_falls_back_to_null_columns_creates_no_facts():
    pa = analyze_manifest(project("p").data)
    stg = pa.by_name("stg_charge")
    assert stg.status == "needs-database"
    assert "get_columns_in_relation" in stg.error
    assert "dbt compile" in stg.error
    assert not stg.inferred.keys
    assert not stg.inferred.props.consts
    assert stg.analysis is None
    joined = pa.by_name("joined")
    assert joined.status == "ok"
    # before: charge_id was the constant NULL, the grain "(single row)" and the test "proven"
    assert joined.inferred.describe() == "unknown"
    assert [t.verdict for t in joined.tests] == ["unproven"]


def test_fivetran_fill_staging_columns_selects_the_columns_by_name():
    pa = analyze_manifest(project("fivetran_utils").data)
    stg = pa.by_name("stg_charge")
    assert stg.status == "ok", stg.error
    assert "cast(null" not in stg.sql
    assert "id as charge_id" in stg.sql
    assert '"group" as charge_group' in stg.sql
    assert stg.inferred.columns == ("charge_id", "customer_id", "amount", "charge_group", "is_biggest")
    assert not stg.inferred.props.consts
    assert pa.by_name("joined").inferred.describe() == "unknown"
    assert [t.verdict for t in pa.by_name("joined").tests] == ["unproven"]


def test_fivetran_fill_staging_columns_with_documented_columns_runs_the_real_macro():
    m = project("fivetran_utils")
    m.data["nodes"][m.uid("stg_charge_tmp")]["columns"] = {c: {"name": c} for c in ("id", "amount")}
    stg = analyze_manifest(m.data).by_name("stg_charge")
    assert stg.status == "ok", stg.error
    assert "id as charge_id" in stg.sql
    assert "cast(null as varchar) as customer_id" in stg.sql


UNION_CONNECTIONS = """{% macro union_connections(connection_dictionary, single_source_name, single_table_name) %}
{%- set relation = adapter.get_relation(database=source(single_source_name, single_table_name).database,
                                        schema=source(single_source_name, single_table_name).schema,
                                        identifier=single_table_name) -%}
{% if relation is not none -%}
select * from {{ source(single_source_name, single_table_name) }} as source_table
{% else %}
select cast(null as varchar) as _dbt_source_relation limit 0
{%- endif -%}
{% endmacro %}"""


def test_does_the_relation_exist_is_a_question_for_the_database():
    m = Mini()
    m.source("stripe", "charge")
    m.macro("union_connections", UNION_CONNECTIONS)
    m.model("tmp", "{{ union_connections('x', 'stripe', 'charge') }}", compiled=False)
    m.model("m", "select * from {{ ref('tmp') }}", deps=["tmp"], compiled=False)
    pa = analyze_manifest(m.data)
    tmp = pa.by_name("tmp")
    # before: the "relation is missing" branch was rendered, and LIMIT 0 made everything one row
    assert tmp.status == "needs-database"
    assert "get_relation" in tmp.error
    assert pa.by_name("m").grain == "unknown"


def test_fivetran_union_connections_reads_the_source():
    m = Mini()
    m.source("stripe", "charge")
    m.macro("union_connections", UNION_CONNECTIONS, package="fivetran_utils")
    m.model("tmp", "{{ fivetran_utils.union_connections('x', 'stripe', 'charge') }}", compiled=False)
    tmp = analyze_manifest(m.data).by_name("tmp")
    assert tmp.status == "ok", tmp.error
    assert 'from "raw"."stripe"."charge" as source_table' in tmp.sql
    assert "limit 0" not in tmp.sql
    assert tmp.grain == "unknown"


def test_a_value_from_the_database_is_a_constant_nobody_knows():
    m = Mini()
    m.source("raw", "events")
    max_d = "{% set d = run_query('select max(d) from t').columns[0].values()[0] %}"
    m.model("m", max_d + "select id, max(x) as x from {{ source('raw', 'events') }} where d >= '{{ d }}' group by id",
            compiled=False)  # fmt: skip
    # two values from two queries are not known to differ: the branches are not disjoint by construction
    m.model("u", max_d + "select id, '{{ d }}' as tag from {{ ref('m') }} union all "
                         "select id, '{{ d }}' as tag from {{ ref('m') }}", deps=["m"], compiled=False)  # fmt: skip
    m.model("lit", max_d + "select id, 'a' as tag from {{ ref('m') }} union all "
                           "select id, '{{ d }}' as tag from {{ ref('m') }}", deps=["m"], compiled=False)  # fmt: skip
    pa = analyze_manifest(m.data)
    r = pa.by_name("m")
    assert r.status == "ok"
    assert r.grain == "(id)"
    assert "__grainlint_db_value__" in r.sql
    assert pa.by_name("u").status == "ok"
    assert pa.by_name("u").grain == "unknown"
    assert pa.by_name("lit").grain == "unknown"


def test_a_value_from_the_database_equated_with_a_column_is_no_literal():
    m = Mini()
    m.source("raw", "events")
    m.model("m", "{% set d = run_query('q').columns[0].values()[0] %}"
                 "select id, d from {{ source('raw', 'events') }} where d = '{{ d }}' group by id, d", compiled=False)  # fmt: skip
    r = analyze_manifest(m.data).by_name("m")
    # d holds one value in this run, whatever it is; it is not the constant '' any more
    assert r.status == "ok"
    assert r.grain == "(id)"
    assert not r.inferred.props.consts


def test_values_listed_by_the_database_shape_the_sql():
    m = Mini()
    m.source("raw", "events")
    m.macro(
        "get_column_values",
        "{% macro get_column_values(table, column, default=none) %}{% endmacro %}",
        package="dbt_utils",
    )
    m.model("pivot", "select id {% for k in dbt_utils.get_column_values(source('raw', 'events'), 'kind', default=['a']) %}"
                     ", sum(case when kind = '{{ k }}' then 1 end) as n_{{ k }}{% endfor %} "
                     "from {{ source('raw', 'events') }} group by id", compiled=False)  # fmt: skip
    r = analyze_manifest(m.data).by_name("pivot")
    assert r.status == "needs-database"
    assert "get_column_values" in r.error
    assert "n_a" in r.sql  # the caller's default still renders, for the reader


def test_an_incremental_branch_shaped_by_the_database_proves_nothing():
    m = Mini()
    m.source("raw", "events")
    m.model("m", "select id, max(x) as x from {{ source('raw', 'events') }} "
                 "{% if is_incremental() %}{% for p in run_query('show partitions') %}{% endfor %}{% endif %} group by id",
            compiled=False, materialized="incremental", config={"unique_key": "id"})  # fmt: skip
    r = analyze_manifest(m.data).by_name("m")
    assert r.status == "ok"
    assert not r.inferred.keys
    assert any("incremental branch not analysed" in n and "run_query" in n for n in r.notes)


def test_other_adapter_methods_are_questions_too():
    m = Mini()
    m.model("m", "select {% if adapter.check_schema_exists('db', 's') %}1{% else %}2{% endif %} as x", compiled=False)
    r = analyze_manifest(m.data).by_name("m")
    assert r.status == "needs-database"
    assert "check_schema_exists" in r.error


def test_compiled_sql_is_not_second_guessed():
    m = Mini()
    m.model("m", "select 1 as x", compiled=True)
    m.data["nodes"][m.uid("m")]["raw_code"] = (
        "{% for c in adapter.get_columns_in_relation(this) %}{% endfor %}select 1 as x"
    )
    r = analyze_manifest(m.data).by_name("m")
    assert r.status == "ok"
    assert r.grain == "(single row)"


def test_one_value_of_a_list_from_the_database_is_a_value():
    m = Mini()
    m.source("raw", "events")
    m.macro(
        "get_column_values",
        "{% macro get_column_values(table, column, default=none) %}{% endmacro %}",
        package="dbt_utils",
    )
    m.model("latest", "{% set ts = dbt_utils.get_column_values(source('raw', 'events'), 'ts') %}"
                      "select id, max(x) as x from {{ source('raw', 'events') }} where ts = '{{ ts[0] }}' group by id",
            compiled=False)  # fmt: skip
    r = analyze_manifest(m.data).by_name("latest")
    assert r.status == "ok", r.error
    assert "ts = '__grainlint_db_value__1'" in r.sql
    assert r.grain == "(id)"


def test_a_projects_own_is_incremental_macro_does_not_ask_the_database():
    # Spellbook overrides is_incremental() with a macro that looks the target up with adapter.get_relation
    m = Mini()
    m.source("raw", "events")
    m.macro("is_incremental", "{% macro is_incremental() %}{% set r = adapter.get_relation(this.database, this.schema, this.table) %}"
                              "{{ return(r is not none) }}{% endmacro %}")  # fmt: skip
    m.macro("events", "{% macro events() %}select id, max(x) as x from {{ source('raw', 'events') }} "
                      "{% if is_incremental() %}where x > 1{% endif %} group by id{% endmacro %}")  # fmt: skip
    m.model("m", "{{ events() }}", compiled=False, materialized="incremental", config={"unique_key": "id"})
    r = analyze_manifest(m.data).by_name("m")
    assert r.status == "ok", r.error
    assert "where x > 1" not in r.sql
    assert r.inferred.describe() == "(id)"
    assert not r.notes


def test_relations_can_be_assumed_to_exist():
    m = Mini()
    m.source("stripe", "charge")
    m.macro("union_connections", UNION_CONNECTIONS)
    m.model("tmp", "{{ union_connections('x', 'stripe', 'charge') }}", compiled=False)
    tmp = analyze_manifest(m.data, assume_relations_exist=True).by_name("tmp")
    assert tmp.status == "ok"
    assert "limit 0" not in tmp.sql
    assert any("--assume-relations-exist" in n for n in tmp.notes)


def test_a_predicate_computed_from_the_data_is_left_out():
    # Flipside's fsc_utils.dynamic_range_predicate queries the batch and returns "col between a and b or ..."
    m = Mini()
    m.source("raw", "events")
    m.macro("dynamic_range_predicate", "{% macro dynamic_range_predicate(source, col) %}{% set r = run_query('q') %}"
                                       "{% for row in r.rows %}{{ col }} = {{ row[0] }} or {% endfor %}1=0{% endmacro %}",
            package="fsc_utils")  # fmt: skip
    m.model("m", "select id, max(x) as x from {{ source('raw', 'events') }} "
                 "where {{ fsc_utils.dynamic_range_predicate('t', 'd') }} group by id", compiled=False)  # fmt: skip
    r = analyze_manifest(m.data).by_name("m")
    assert r.status == "ok", r.error
    assert "where 1=1 group by id" in r.sql
    assert r.grain == "(id)"
