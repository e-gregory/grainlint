{#- Stand-ins for the fivetran_utils macros the Fivetran fixtures call.

    fivetran/dbt_fivetran_utils is published without a licence, so its macros are not
    redistributed here. These are written for this benchmark (MIT, like grainlint): the same
    names and arguments, the BigQuery SQL the fixtures were parsed for, and the same questions
    to the database (adapter.get_relation, which grainlint answers offline). fill_staging_columns
    and union_relations(_custom) only have to exist: grainlint replaces them at render time.
    tests/replay/fixture.py swaps them in for the originals, and its build fails unless the
    analysis is unchanged by the swap. -#}

{% macro enabled_vars(vars) %}
{%- for v in vars if var(v, True) == False %}{{ return(False) }}{% endfor -%}
{{ return(True) }}
{% endmacro %}

{% macro fill_staging_columns(source_columns, staging_columns) %}
{%- for c in staging_columns %}{{ ',' if not loop.first }} {{ c.name }}{% endfor -%}
{% endmacro %}

{% macro union_relations(relations, aliases=none, column_override=none, include=[], exclude=[], source_column_name=none) %}
{%- for r in relations %}{{ ' union all ' if not loop.first }}select * from {{ r }}{% endfor -%}
{% endmacro %}

{% macro union_relations_custom(relations, aliases=none, column_override=none, include=[], exclude=[], source_column_name='_dbt_source_relation', where=none) %}
{{- fivetran_utils.union_relations(relations) -}}
{% endmacro %}

{% macro _gl_empty() %}select cast(null as {{ dbt.type_string() }}) as _dbt_source_relation limit 0{% endmacro %}

{% macro union_data(table_identifier, database_variable, schema_variable, default_database, default_schema, default_variable, union_schema_variable='union_schemas', union_database_variable='union_databases') %}
{%- set found = [] -%}
{%- if var(union_schema_variable, none) -%}
  {%- for s in var(union_schema_variable) -%}
    {%- set r = adapter.get_relation(database=var(database_variable, default_database), schema=s, identifier=table_identifier) -%}
    {%- if r is not none %}{% do found.append(r) %}{% endif -%}
  {%- endfor -%}
  {{ dbt_utils.union_relations(found) if found else fivetran_utils._gl_empty() }}
{%- elif var(union_database_variable, none) -%}
  {%- for d in var(union_database_variable) -%}
    {%- set r = adapter.get_relation(database=d, schema=var(schema_variable, default_schema), identifier=table_identifier) -%}
    {%- if r is not none %}{% do found.append(r) %}{% endif -%}
  {%- endfor -%}
  {{ dbt_utils.union_relations(found) if found else fivetran_utils._gl_empty() }}
{%- else -%}
  {%- set src = source(default_schema, table_identifier) -%}
  {%- set r = adapter.get_relation(database=src.database, schema=src.schema, identifier=var(default_schema ~ '_' ~ table_identifier ~ '_identifier', table_identifier)) -%}
  {%- if r is not none %}select * from {{ r }}{% else %}{{ fivetran_utils._gl_empty() }}{% endif -%}
{%- endif -%}
{% endmacro %}

{% macro union_connections(connection_dictionary, single_source_name, single_table_name, default_identifier=single_table_name) %}
{%- set connections = var(connection_dictionary, []) -%}
{%- set ident = var(single_source_name ~ '_' ~ single_table_name ~ '_identifier', default_identifier) -%}
{%- if connections | length > 0 -%}
  {%- set found = [] -%}
  {%- for c in connections -%}
    {%- set r = adapter.get_relation(database=c.database or target.database, schema=c.schema or single_source_name, identifier=ident) -%}
    {%- if r is not none %}{% do found.append(r) %}{% endif -%}
  {%- endfor -%}
  {{ fivetran_utils.union_relations_custom(found, source_column_name='_dbt_source_relation') if found else fivetran_utils._gl_empty() }}
{%- else -%}
  {%- set src = source(single_source_name, single_table_name) -%}
  {%- set r = adapter.get_relation(database=src.database, schema=src.schema, identifier=ident) -%}
  {%- if r is not none %}select {{ dbt_utils.star(from=src) }} from {{ src }} as source_table{% else %}{{ fivetran_utils._gl_empty() }}{% endif -%}
{%- endif -%}
{% endmacro %}

{% macro source_relation(union_schema_variable='union_schemas', union_database_variable='union_databases') %}
{%- set names = var(union_schema_variable, none) or var(union_database_variable, none) -%}
{%- if names -%}
, case {% for n in names %}when lower(replace(replace(_dbt_source_relation,'"',''),'`','')) like '%{{ '.' if var(union_schema_variable, none) }}{{ n | lower }}.%' then '{{ n | lower }}' {% endfor %}end as source_relation
{%- else -%}
, cast('' as {{ dbt.type_string() }}) as source_relation
{%- endif -%}
{% endmacro %}

{% macro apply_source_relation(package_name, use_package_prefix=true) %}
{%- set p = package_name ~ '_' if use_package_prefix else '' -%}
{%- if var(package_name ~ '_sources', []) | length > 0 -%}
, _dbt_source_relation as source_relation
{%- elif var(p ~ 'union_schemas', []) | length > 0 or var(p ~ 'union_databases', []) | length > 0 -%}
{{ fivetran_utils.source_relation(union_schema_variable=p ~ 'union_schemas', union_database_variable=p ~ 'union_databases') }}
{%- else -%}
, cast('{{ var(package_name ~ "_database", target.database) ~ "." ~ var(package_name ~ "_schema", package_name) }}' as {{ dbt.type_string() }}) as source_relation
{%- endif -%}
{% endmacro %}

{% macro partition_by_source_relation(package_name, has_other_partitions='yes', alias=None, package_prefix_union_variable=true) %}
{%- set p = package_name ~ '_' if package_prefix_union_variable else '' -%}
{%- set many = var(p ~ 'union_schemas', []) | length > 1 or var(p ~ 'union_databases', []) | length > 1 or var(package_name ~ '_sources', []) | length > 1 -%}
{%- set col = ('' if alias is none else alias ~ '.') ~ 'source_relation' -%}
{%- if many %}{{ ('partition by ' if has_other_partitions == 'no' else ', ') ~ col }}{% endif -%}
{% endmacro %}

{% macro add_pass_through_columns(base_columns, pass_through_var) %}
{%- for c in pass_through_var or [] -%}
  {%- if c is mapping -%}
    {%- set d = {"name": c.name, "datatype": c.datatype or dbt.type_string()} -%}
    {%- if c.alias %}{% do d.update({"alias": c.alias}) %}{% endif -%}
    {%- do base_columns.append(d) -%}
  {%- else -%}
    {%- do base_columns.append({"name": c, "datatype": dbt.type_string()}) -%}
  {%- endif -%}
{%- endfor -%}
{% endmacro %}

{% macro fill_pass_through_columns(pass_through_variable) %}
{%- for f in var(pass_through_variable) or [] -%}
  {%- if f is mapping %}, {{ f.transform_sql ~ ' as ' if f.transform_sql }}{{ f.alias or f.name }}{% else %}, {{ f }}{% endif %}
{% endfor -%}
{% endmacro %}

{% macro persist_pass_through_columns(pass_through_variable, identifier=none, transform='') %}
{%- for f in var(pass_through_variable, none) or [] -%}
, {{ transform }}({{ identifier ~ '.' if identifier }}{{ f.alias or f.name }}) as {{ f.alias or f.name }}
{% endfor -%}
{% endmacro %}

{% macro calculated_fields(variable) %}
{%- for f in var(variable, none) or [] %}, {{ f.transform_sql }} as {{ f.name }}
{% endfor -%}
{% endmacro %}

{% macro remove_prefix_from_columns(columns, prefix='', exclude=[]) %}
{%- for c in columns if c.name not in exclude -%}
{{ c.name }}{{ ' as ' ~ c.name[prefix | length:] if c.name[:prefix | length] | lower == prefix }}{{ ',' if not loop.last }}
{% endfor -%}
{% endmacro %}

{% macro quote_column(column) %}
{%- if column.quote is defined and column.quote %}`{{ column.name }}`{% else %}{{ column.name }}{% endif -%}
{% endmacro %}

{% macro string_agg(field_to_agg, delimiter) %}string_agg({{ field_to_agg }}, {{ delimiter }}){% endmacro %}

{% macro array_agg(field_to_agg) %}array_agg({{ field_to_agg }}){% endmacro %}

{% macro json_extract(string, string_path) %}json_extract_scalar({{ string }}, '$.{{ string_path }}'){% endmacro %}

{% macro percentile(percentile_field, partition_field, percent) %}percentile_cont({{ percentile_field }}, {{ percent }}) over (partition by {{ partition_field }}){% endmacro %}

{% macro pivot_json_extract(string, list_of_properties) %}
{%- for p in list_of_properties -%}
{%- set name = p.name if p is mapping else p -%}
replace({{ fivetran_utils.json_extract(string, name) }}, '"', '') as {{ p.alias if p is mapping and p.alias else name | replace(' ', '_') | replace('.', '_') | lower }}{{ ',' if not loop.last }}
{% endfor -%}
{% endmacro %}
