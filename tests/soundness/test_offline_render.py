"""Offline renders, checked against what dbt would really have compiled.

grainlint renders a model's Jinja without a database.  Each scenario below also states the
SQL dbt compiles *with* one (the columns that exist, the values the queries return), builds
every model from that SQL in DuckDB over random data, and checks each fact grainlint
inferred from its offline render against the rows.  An answer the database never gave must
not have produced any.
"""

from __future__ import annotations

import random

import duckdb
import pytest

from grainlint.dbt import analyze_manifest
from tests.dbt.mini import Mini
from tests.support.oracle import check_relation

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
  {"name": "id", "datatype": "integer", "alias": "charge_id"},
  {"name": "customer_id", "datatype": "integer"},
  {"name": "amount", "datatype": "integer"},
  {"name": "status", "datatype": "varchar"}]) }}{% endmacro %}"""
UNION_CONNECTIONS = """{% macro union_connections(connection_dictionary, single_source_name, single_table_name) %}
{%- set relation = adapter.get_relation(database='raw', schema=single_source_name, identifier=single_table_name) -%}
{% if relation is not none -%}
select * from {{ source(single_source_name, single_table_name) }} as source_table
{% else %}
select cast(null as varchar) as _dbt_source_relation limit 0
{%- endif -%}
{% endmacro %}"""
MAX_D = "{% set d = run_query('select max(amount) from raw.stripe.charge').columns[0].values()[0] %}"


def staging(package: str, present: tuple[str, ...]) -> tuple[Mini, dict[str, str]]:
    """A Fivetran-style package whose source table has only the columns ``present``."""
    m = Mini()
    m.source("stripe", "charge")
    m.source("stripe", "refund")
    m.macro("fill_staging_columns", FILL, package=package)
    m.macro("union_connections", UNION_CONNECTIONS, package=package)
    m.macro("get_charge_columns", COLUMNS)
    m.model("stg_charge_tmp", f"{{{{ {package}.union_connections('x', 'stripe', 'charge') }}}}", compiled=False)
    m.model("stg_charge", f"""with base as (select * from {{{{ ref('stg_charge_tmp') }}}}),
        fields as (select {{{{ {package}.fill_staging_columns(adapter.get_columns_in_relation(ref('stg_charge_tmp')),
                                                    get_charge_columns()) }}}} from base)
        select *, row_number() over (partition by customer_id order by amount desc, charge_id) = 1 as is_biggest
        from fields""", deps=["stg_charge_tmp"], compiled=False)  # fmt: skip
    m.model("refunds", "select refund_id, charge_id, amount from {{ source('stripe', 'refund') }}", compiled=False)
    m.model("joined", "select r.refund_id, c.charge_id, c.customer_id, c.status from {{ ref('refunds') }} r "
                      "join {{ ref('stg_charge') }} c on c.charge_id = r.charge_id",
            deps=["refunds", "stg_charge"], compiled=False)  # fmt: skip
    m.model("per_customer", "select customer_id, status, count(*) as n from {{ ref('stg_charge') }} group by customer_id, status",
            deps=["stg_charge"], compiled=False)  # fmt: skip
    m.model("biggest", "select * from {{ ref('stg_charge') }} where is_biggest", deps=["stg_charge"], compiled=False)
    m.model("left_joined", "select r.refund_id, b.customer_id from {{ ref('refunds') }} r "
                           "left join {{ ref('biggest') }} b on b.customer_id = r.charge_id",
            deps=["refunds", "biggest"], compiled=False)  # fmt: skip
    cols = [("id", "charge_id", "integer"), ("customer_id", "customer_id", "integer"), ("amount", "amount", "integer"),
            ("status", "status", "varchar")]  # fmt: skip
    filled = ", ".join(f"{n} as {a}" if n in present else f"cast(null as {t}) as {a}" for n, a, t in cols)
    truth = {
        "stg_charge_tmp": 'select * from "raw"."stripe"."charge" as source_table',
        "stg_charge": f"""with base as (select * from "db"."main"."stg_charge_tmp"), fields as (select {filled} from base)
            select *, row_number() over (partition by customer_id order by amount desc, charge_id) = 1 as is_biggest
            from fields""",
    }
    return m, truth


def values() -> tuple[Mini, dict[str, str]]:
    """Values fetched from the database at compile time and pasted into the SQL."""
    m = Mini()
    m.source("stripe", "charge")
    m.model(
        "recent",
        MAX_D + "select id, amount from {{ source('stripe', 'charge') }} where amount >= {{ d }}",
        compiled=False,
    )
    m.model("exact", MAX_D + "select id, amount, status from {{ source('stripe', 'charge') }} "
                             "where amount = {{ d }} group by id, amount, status", compiled=False)  # fmt: skip
    m.model("tagged", MAX_D + "select id, '{{ d }}' as tag from {{ ref('exact') }} union all "
                              "select id, '{{ d }}' as tag from {{ ref('exact') }}", deps=["exact"], compiled=False)  # fmt: skip
    m.model("half_tagged", MAX_D + "select id, '7' as tag from {{ ref('exact') }} union all "
                                   "select id, '{{ d }}' as tag from {{ ref('exact') }}", deps=["exact"], compiled=False)  # fmt: skip
    m.model("joined", MAX_D + "select e.id, r.amount from {{ ref('exact') }} e join {{ ref('recent') }} r "
                              "on r.amount = e.amount and r.amount = {{ d }}", deps=["exact", "recent"], compiled=False)  # fmt: skip
    src = '"raw"."stripe"."charge"'
    truth = {
        "recent": f"select id, amount from {src} where amount >= 7",
        "exact": f"select id, amount, status from {src} where amount = 7 group by id, amount, status",
        "tagged": 'select id, \'7\' as tag from "db"."main"."exact" union all select id, \'7\' as tag from "db"."main"."exact"',
        "half_tagged": 'select id, \'7\' as tag from "db"."main"."exact" union all select id, \'7\' as tag from "db"."main"."exact"',
        "joined": 'select e.id, r.amount from "db"."main"."exact" e join "db"."main"."recent" r on r.amount = e.amount and r.amount = 7',
    }
    return m, truth


SCENARIOS = {
    "fivetran, all columns present": lambda: staging("fivetran_utils", ("id", "customer_id", "amount", "status")),
    "fivetran, a column missing": lambda: staging("fivetran_utils", ("id", "customer_id", "amount")),
    "fivetran, the key columns missing": lambda: staging("fivetran_utils", ("amount", "status")),
    "a project's own copy of the macros": lambda: staging("p", ("id", "amount")),
    "values from run_query": values,
}


def database(seed: int) -> duckdb.DuckDBPyConnection:
    rng = random.Random(seed)
    con = duckdb.connect()
    con.execute("attach ':memory:' as raw; attach ':memory:' as db; create schema raw.stripe")
    con.execute("create table raw.stripe.charge (id integer, customer_id integer, amount integer, status varchar)")
    con.execute("create table raw.stripe.refund (refund_id integer, charge_id integer, amount integer)")

    def val(hi: int):
        return None if rng.random() < 0.1 else rng.randint(1, hi)

    for _ in range(rng.randint(8, 40)):
        con.execute(
            "insert into raw.stripe.charge values (?, ?, ?, ?)",
            [val(12), val(4), rng.choice([5, 6, 7, 7]), rng.choice(["a", "b", None])],
        )
    for _ in range(rng.randint(8, 40)):
        con.execute("insert into raw.stripe.refund values (?, ?, ?)", [val(30), val(12), val(9)])
    return con


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_facts_from_an_offline_render_hold_on_what_dbt_compiles(scenario):
    m, truth = SCENARIOS[scenario]()
    pa = analyze_manifest(m.data)
    checked = keyed = 0
    for seed in range(12):
        con = database(seed)
        for node in pa.manifest.order():
            res = pa.results[node.unique_id]
            sql = truth.get(node.name)
            if sql is None:  # no database question in this model: the offline render is what dbt compiles
                assert res.status == "ok", (node.name, res.error)
                sql = res.sql
            assert "__grainlint_db_value__" not in sql
            table = f'"db"."main"."{node.name}"'
            con.execute(f"create table {table} as {sql}")
            violations = check_relation(con, table, res.inferred)
            assert not violations, (
                f"{scenario} / {node.name} (seed {seed})\ngrain: {res.inferred.describe()}\n"
                + "\n".join(map(str, violations))
            )
            checked += 1
            keyed += bool(res.inferred.keys)
        con.close()
    assert checked, "the scenario should prove something, or it checks nothing"
    assert keyed, "the scenario should prove something, or it checks nothing"
