"""dbt layer on handcrafted manifests: tests as facts, verdicts, materialisations."""

from __future__ import annotations

import pytest

from grainlint import Options
from grainlint.dbt import analyze_manifest

from .mini import Mini

pytestmark = pytest.mark.dbt


def base() -> Mini:
    m = Mini()
    m.seed("raw_orders", ["id", "customer_id", "amount", "day"])
    m.seed("raw_items", ["order_id", "line_no", "qty"])
    m.unique("raw_orders", "id")
    m.not_null("raw_orders", "id")
    m.combo("raw_items", ["order_id", "line_no"])
    return m


def verdicts(pa, model):
    return [(t.test.columns, t.verdict, t.strength) for t in pa.by_name(model).tests]


def test_upstream_tests_become_keys():
    m = base()
    m.model("orders", 'select id as order_id, customer_id from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("orders", "order_id")
    pa = analyze_manifest(m.data)
    assert pa.by_name("orders").grain == "(order_id)"
    assert verdicts(pa, "orders") == [(("order_id",), "proven", "strict")]
    assert pa.by_name("orders").grain_origin == "inferred"
    assert pa.by_name("raw_orders").grain == "(id)"


def test_a_models_own_test_is_never_used_to_prove_itself():
    m = base()
    m.model("by_customer", 'select customer_id, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("by_customer", "customer_id")
    pa = analyze_manifest(m.data)
    r = pa.by_name("by_customer")
    assert verdicts(pa, "by_customer") == [(("customer_id",), "unproven", None)]
    assert r.inferred.describe() == "unknown"
    # ...but downstream models may rely on it (dbt would have failed the build otherwise)
    assert r.grain == "(customer_id)?"
    assert r.grain_origin == "tested"


def test_downstream_relies_on_an_unproven_but_enforced_test():
    m = base()
    m.model("by_customer", 'select customer_id, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("by_customer", "customer_id")
    m.model("d", 'select o.id, c.amount from "db"."main"."raw_orders" o join "db"."main"."by_customer" c '
                 "on c.customer_id = o.customer_id", deps=["raw_orders", "by_customer"])  # fmt: skip
    pa = analyze_manifest(m.data)
    assert pa.by_name("d").grain == "(id)"
    (j,) = pa.by_name("d").joins
    assert j.cardinality == "many_to_one"


@pytest.mark.parametrize("config", [{"severity": "warn"}, {"error_if": ">10"}, {"limit": 100}, {"where": "amount > 0"}])
def test_lenient_or_filtered_tests_are_not_facts(config):
    m = base()
    m.model("by_customer", 'select customer_id, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("by_customer", "customer_id", **config)
    pa = analyze_manifest(m.data)
    assert pa.by_name("by_customer").grain == "unknown"
    (t,) = pa.by_name("by_customer").tests
    assert t.verdict == ("conditional" if "where" in config else "unproven")


def test_unique_test_is_lax_but_combination_test_is_strict():
    m = base()
    m.model("a", 'select customer_id as k, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("a", "k")
    m.model("b", 'select customer_id as k, day as d from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.combo("b", ["k", "d"])
    pa = analyze_manifest(m.data)
    assert pa.by_name("a").grain == "(k)?"  # dbt's unique test ignores NULLs
    assert pa.by_name("b").grain == "(d, k)"  # GROUP BY semantics: NULLs collide


def test_not_null_test_upgrades_a_unique_test_to_a_strict_key():
    m = base()
    m.model("a", 'select customer_id as k, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("a", "k")
    m.not_null("a", "k")
    assert analyze_manifest(m.data).by_name("a").grain == "(k)"


def test_combination_test_needs_strict_proof():
    # GROUP BY proves the strict key; a pass-through of a lax key does not
    m = base()
    m.model("a", 'select customer_id as k, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("a", "k")
    m.model("b", 'select k, amount from "db"."main"."a"', deps=["a"])
    m.combo("b", ["k"])
    m.unique("b", "k")
    pa = analyze_manifest(m.data)
    got = {(t.test.name, t.verdict) for t in pa.by_name("b").tests}
    assert got == {("unique", "proven"), ("dbt_utils.unique_combination_of_columns", "unproven")}
    (t,) = [t for t in pa.by_name("b").tests if t.verdict == "unproven"]
    assert "NULL" in t.note


def test_implied_by_sibling_test():
    m = base()
    m.model(
        "a", 'select customer_id as k, customer_id as k2, amount from "db"."main"."raw_orders"', deps=["raw_orders"]
    )
    m.unique("a", "k")
    m.unique("a", "k2")
    pa = analyze_manifest(m.data)
    assert sorted(t.verdict for t in pa.by_name("a").tests) == ["implied", "implied"]
    assert pa.summary()["unique_tests_implied_by_sibling"] == 2


def test_wider_than_needed():
    m = base()
    m.model("items", 'select * from "db"."main"."raw_items"', deps=["raw_items"])
    m.combo("items", ["order_id", "line_no", "qty"])
    pa = analyze_manifest(m.data)
    (t,) = pa.by_name("items").tests
    assert (t.verdict, t.narrower) == ("proven", ("line_no", "order_id"))


def test_ephemeral_models_are_resolved_through_their_cte_name():
    m = base()
    m.model("eph", 'select customer_id, sum(amount) total from "db"."main"."raw_orders" group by 1',
            deps=["raw_orders"], materialized="ephemeral")  # fmt: skip
    m.model("final", "with __dbt__cte__eph as (select customer_id, sum(amount) total from \"db\".\"main\".\"raw_orders\" "
                     "group by 1) select * from __dbt__cte__eph", deps=["eph"])  # fmt: skip
    pa = analyze_manifest(m.data)
    assert pa.by_name("eph").grain == "(customer_id)"
    assert pa.by_name("final").grain == "(customer_id)"


def test_sources_with_tests_and_unknown_sources():
    m = Mini()
    m.source("crm", "accounts", ["id", "name"])
    m.source("crm", "notes")
    m.unique("accounts", "id")
    m.model("j", 'select a.id, n.body from "raw"."crm"."accounts" a join "raw"."crm"."notes" n on n.account_id = a.id',
            deps=["accounts", "notes"])  # fmt: skip
    pa = analyze_manifest(m.data)
    (j,) = pa.by_name("j").joins
    assert j.cardinality == "unknown"
    assert "n" in j.message
    assert [(r.name, x.right) for r, x in pa.unknown_joins()] == [("j", "n")]
    assert j.right_tables == ["source.p.crm.notes"]


# ---------------------------------------------------------------- incremental / snapshot
AGG = 'select customer_id, day, sum(amount) total from "db"."main"."raw_orders" group by 1, 2'


def test_incremental_merge_on_proven_key():
    m = base()
    m.model("inc", AGG, deps=["raw_orders"], materialized="incremental", config={"unique_key": ["customer_id", "day"]})
    pa = analyze_manifest(m.data)
    r = pa.by_name("inc")
    assert r.grain == "(customer_id, day)?"  # a merge never matches NULL keys, so NULL-key rows can pile up
    (d,) = r.declared
    assert (d.source, d.verdict) == ("unique_key", "proven")


def test_incremental_append_keeps_no_key():
    m = base()
    m.model("inc", AGG, deps=["raw_orders"], materialized="incremental")
    pa = analyze_manifest(m.data)
    r = pa.by_name("inc")
    assert r.grain == "unknown"
    assert r.per_run_only
    assert r.inferred.describe() == "(customer_id, day)"
    assert "per-run keys do not carry over" in r.notes[0]


def test_incremental_append_strategy_with_unique_key_is_still_append():
    m = base()
    m.model("inc", AGG, deps=["raw_orders"], materialized="incremental",
            config={"unique_key": "customer_id", "incremental_strategy": "append"})  # fmt: skip
    assert analyze_manifest(m.data).by_name("inc").grain == "unknown"


def test_unproven_unique_key_is_trusted_by_default_and_labelled():
    m = base()
    sql = 'select customer_id, amount from "db"."main"."raw_orders"'
    m.model("inc", sql, deps=["raw_orders"], materialized="incremental", config={"unique_key": "customer_id"})
    m.unique("inc", "customer_id")
    m.model("down", 'select customer_id from "db"."main"."inc"', deps=["inc"])
    m.unique("down", "customer_id")
    pa = analyze_manifest(m.data)
    (d,) = pa.by_name("inc").declared
    # raw_orders is one row per id, and id is not selected: nothing makes customer_id unique
    assert d.verdict == "unproven"
    assert d.tested
    assert "one row per (raw_orders.id)" in d.detail
    # the model's own test only restates the config: it is the thing that checks it, so it is not redundant
    assert [t.verdict for t in pa.by_name("inc").tests] == ["declared"]
    (t,) = pa.by_name("down").tests
    assert t.verdict == "proven"
    assert any(a.startswith("config:inc.unique_key") for a in t.assumptions)
    assert pa.redundant_tests(include_assumed=False) == []

    strict = analyze_manifest(m.data, trust_unique_key=False)
    assert strict.by_name("inc").inferred.describe() == "unknown"
    assert [t.verdict for t in strict.by_name("inc").tests] == ["unproven"]


def test_declared_key_coarser_than_the_query_grain():
    m = base()
    m.model("inc", AGG, deps=["raw_orders"], materialized="incremental", config={"unique_key": "customer_id"})
    pa = analyze_manifest(m.data)
    (d,) = pa.by_name("inc").declared
    assert d.verdict == "coarser"
    assert "(customer_id, day)" in d.detail
    assert not d.tested
    assert [(r.name, x.verdict) for r, x in pa.declared_issues()] == [("inc", "coarser")]


def test_declared_key_wider_than_the_query_grain():
    m = base()
    m.model("t", 'select customer_id, max(day) d, sum(amount) total from "db"."main"."raw_orders" group by 1',
            deps=["raw_orders"], materialized="incremental", config={"unique_key": ["customer_id", "d"]})  # fmt: skip
    (d,) = analyze_manifest(m.data).by_name("t").declared
    assert d.verdict == "narrower"
    assert "(customer_id)" in d.detail


def test_snapshot_keys():
    m = base()
    m.model("snap", 'select * from "db"."main"."raw_orders"', deps=["raw_orders"], kind="snapshot",
            materialized="snapshot", config={"unique_key": "id", "strategy": "check"})  # fmt: skip
    m.model("current", 'select id, amount from "db"."main"."snap" where dbt_valid_to is null', deps=["snap"])
    m.model("history", 'select id, amount, dbt_valid_from from "db"."main"."snap"', deps=["snap"])
    m.model("wrong", 'select id, amount from "db"."main"."snap"', deps=["snap"])
    pa = analyze_manifest(m.data)
    assert pa.by_name("snap").grain == "(dbt_scd_id) | (dbt_valid_from, id)?"
    assert pa.by_name("current").grain == "(id)?"
    assert pa.by_name("history").grain == "(dbt_valid_from, id)?"
    assert pa.by_name("wrong").grain == "unknown"  # all versions of a row: id repeats


def test_contract_constraints_are_checked_not_trusted_by_default():
    m = base()
    m.model("c", 'select customer_id, amount from "db"."main"."raw_orders"', deps=["raw_orders"],
            constraints=[{"type": "primary_key", "columns": ["customer_id"]}])  # fmt: skip
    pa = analyze_manifest(m.data)
    assert pa.by_name("c").grain == "unknown"
    (d,) = pa.by_name("c").declared
    assert d.source.startswith("constraint")
    assert d.verdict == "unproven"
    assert "raw_orders.id is not selected" in d.detail
    assert analyze_manifest(m.data, trust_constraints=True).by_name("c").grain == "(customer_id)"


# ---------------------------------------------------------------- robustness
def test_parse_error_is_contained():
    m = base()
    m.model("bad", "select from where (", deps=["raw_orders"])
    m.model("ok", 'select id from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.model("after_bad", 'select * from "db"."main"."bad"', deps=["bad"])
    pa = analyze_manifest(m.data)
    assert pa.by_name("bad").status == "parse-error"
    assert pa.by_name("ok").grain == "(id)"
    assert pa.by_name("after_bad").status == "ok"
    assert pa.by_name("after_bad").grain == "unknown"
    assert pa.summary()["status"] == {"ok": 2, "parse-error": 1}


def test_python_models_and_missing_sql():
    m = base()
    uid = m.model("py", "def model(dbt, session): ...", deps=["raw_orders"])
    m.data["nodes"][uid]["language"] = "python"
    m.data["nodes"][uid]["compiled_code"] = None
    pa = analyze_manifest(m.data)
    assert pa.by_name("py").status == "no-sql"


def test_render_error_is_contained():
    m = base()
    m.model("r", "select {{ undefined_macro_xyz() }} from t", deps=[], compiled=False)
    pa = analyze_manifest(m.data)
    assert pa.by_name("r").status == "render-error"
    assert "undefined_macro_xyz" in pa.by_name("r").error


def test_dependency_cycle_does_not_hang():
    m = base()
    m.model("a", 'select * from "db"."main"."b"')
    m.model("b", 'select * from "db"."main"."a"', deps=["a"])
    m.data["nodes"][m.uid("a")]["depends_on"]["nodes"] = [m.uid("b")]
    pa = analyze_manifest(m.data)
    assert {pa.by_name("a").status, pa.by_name("b").status} == {"ok"}


def test_select_limits_reported_models_but_still_resolves_upstream():
    m = base()
    m.model("orders", 'select id as order_id from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.model("other", "select 1 as x")
    pa = analyze_manifest(m.data, select=["orders"])
    assert [r.name for r in pa.models()] == ["orders"]
    assert pa.by_name("orders").grain == "(order_id)"


def test_strict_options_are_passed_through():
    m = base()
    m.model("h", 'select md5(cast(id as varchar)) as k from "db"."main"."raw_orders"', deps=["raw_orders"])
    assert analyze_manifest(m.data).by_name("h").grain == "(k)"
    assert analyze_manifest(m.data, options=Options.strict()).by_name("h").grain == "unknown"


def test_to_dict_and_summary_shape():
    import json

    m = base()
    m.model("orders", 'select id as order_id from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("orders", "order_id")
    pa = analyze_manifest(m.data)
    d = json.loads(json.dumps(pa.to_dict(with_sql=True)))
    node = next(n for n in d["nodes"] if n["name"] == "orders")
    assert node["grain"] == "(order_id)"
    assert node["tests"][0]["verdict"] == "proven"
    assert node["depends_on"] == ["seed.p.raw_orders"]
    assert node["sql"]
    assert d["summary"]["unique_tests_proven"] == 1


def test_model_order_does_not_depend_on_the_order_of_the_manifest():
    """dbt writes nodes in an order that differs between machines; reports must not."""
    m = base()
    m.model("orders", 'select id as order_id, customer_id from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.model("items", 'select order_id, line_no from "db"."main"."raw_items"', deps=["raw_items"])
    m.model("order_items", 'select o.order_id, i.line_no from "db"."main"."orders" o join "db"."main"."items" i using (order_id)',
            deps=["items", "orders"])  # fmt: skip
    names = [r.name for r in analyze_manifest(m.data).results.values()]  # seeds included
    shuffled = dict(m.data, nodes=dict(reversed(list(m.data["nodes"].items()))))
    for node in shuffled["nodes"].values():
        deps = node.get("depends_on", {}).get("nodes")
        if deps:
            deps.reverse()
    again = analyze_manifest(shuffled)
    assert [r.name for r in again.results.values()] == names
    assert names.index("order_items") > max(names.index("orders"), names.index("items"))
    assert again.by_name("order_items").grain == "(line_no, order_id)"


def test_a_dedup_flag_built_in_a_staging_model_is_a_key_once_filtered_downstream():
    # Fivetran: stg_x has `row_number() over (partition by id ...) = 1 as is_most_recent_record`
    m = Mini()
    m.source("raw", "account_history", ["id", "name", "updated_at"])
    m.source("raw", "messages", ["message_id", "account_id"])
    m.model("stg_history", "select id as account_id, name, updated_at, "
                           "row_number() over (partition by id order by updated_at desc) = 1 as is_most_recent_record "
                           'from "raw"."raw"."account_history"')  # fmt: skip
    m.model("stg_messages", 'select message_id, account_id from "raw"."raw"."messages"')
    m.unique("stg_messages", "message_id")
    m.not_null("stg_messages", "message_id")
    joined = (
        'select m.message_id, h.name from "db"."main"."stg_messages" m left join {h} h on h.account_id = m.account_id'
    )
    m.model("every_version", joined.format(h='"db"."main"."stg_history"'), deps=["stg_messages", "stg_history"])
    m.model("latest", joined.format(h='(select * from "db"."main"."stg_history" where is_most_recent_record)'),
            deps=["stg_messages", "stg_history"])  # fmt: skip
    pa = analyze_manifest(m.data)
    assert pa.by_name("stg_history").inferred.describe() == "unknown"
    assert [j.cardinality for j in pa.by_name("every_version").joins] == ["unknown"]
    assert pa.by_name("every_version").inferred.describe() == "unknown"
    assert [j.cardinality for j in pa.by_name("latest").joins] == ["many_to_one"]
    assert pa.by_name("latest").inferred.describe() == "(message_id)"


# ---- constants of stored models ---------------------------------------------------------------

TRADES_SQL = """
select '{project}' as project, '{version}' as version, tx_hash, evt_index, amount
from "raw"."dex"."{src}"
{{% if is_incremental() %}} where block_time > (select max(block_time) from {{{{ this }}}}) {{% endif %}}
qualify row_number() over (partition by tx_hash, evt_index order by block_time) = 1
"""


def trades_project(third: tuple[str, str] = ("sushi", "2")) -> Mini:
    m = Mini()
    for i, (project, version) in enumerate([("uni", "2"), ("uni", "3"), third]):
        src = f"swaps_{i}"
        m.source("dex", src, ["tx_hash", "evt_index", "amount", "block_time"])
        m.model(f"trades_{i}", TRADES_SQL.format(project=project, version=version, src=src), deps=[src],
                compiled=False, materialized="incremental",
                config={"unique_key": ["tx_hash", "evt_index"], "incremental_strategy": "merge"})  # fmt: skip
    union = " union all ".join(f'select * from "db"."main"."trades_{i}"' for i in range(3))
    m.model("all_trades", union, deps=["trades_0", "trades_1", "trades_2"], materialized="incremental",
            config={"unique_key": ["project", "version", "tx_hash", "evt_index"], "incremental_strategy": "merge"})  # fmt: skip
    return m


def test_literal_constants_of_an_incremental_model_are_facts_of_its_table():
    pa = analyze_manifest(trades_project().data)
    r = pa.by_name("trades_0")
    assert r.known.props.consts == {"project": "'uni'", "version": "'2'"}
    assert {"project", "version"} <= r.known.props.notnull
    # the UNION ALL of the three tables is disjoint by (project, version): no single column is enough
    u = pa.by_name("all_trades")
    assert u.inferred.describe() == "(evt_index, project, tx_hash, version)?"  # a merge key is unique where non-NULL
    assert [d.verdict for d in u.declared] == ["proven"]


def test_two_tables_with_the_same_constants_are_not_disjoint():
    pa = analyze_manifest(trades_project(third=("uni", "2")).data)
    u = pa.by_name("all_trades")
    assert u.inferred.describe() == "unknown"
    assert [d.verdict for d in u.declared] == ["unproven"]
    assert "UNION ALL branches" in u.declared[0].detail


def test_a_value_fixed_only_within_a_run_is_not_a_constant_of_the_table():
    m = base()
    m.model("latest", 'select id, day from "db"."main"."raw_orders" where day = (select max(day) from "db"."main"."raw_orders")',
            deps=["raw_orders"], materialized="incremental")  # fmt: skip
    m.model("today", 'select id, day from "db"."main"."raw_orders" where day = current_date',
            deps=["raw_orders"], materialized="incremental")  # fmt: skip
    m.model("branchy", "select id, {% if is_incremental() %}'b'{% else %}'a'{% endif %} as tag "
            'from "db"."main"."raw_orders"', deps=["raw_orders"], materialized="incremental", compiled=False)  # fmt: skip
    pa = analyze_manifest(m.data)
    for name in ("latest", "today", "branchy"):
        assert pa.by_name(name).known.props.consts == {}, name


def test_a_declared_key_with_constant_columns_is_not_wider_than_the_grain():
    m = base()
    sql = (
        'select \'eth\' as chain, 1 as version, customer_id, sum(amount) total from "db"."main"."raw_orders" group by 3'
    )
    m.model("inc", sql, deps=["raw_orders"], materialized="incremental",
            config={"unique_key": ["chain", "version", "customer_id"]})  # fmt: skip
    m.model("tab", sql, deps=["raw_orders"])
    m.combo("tab", ["chain", "customer_id"])
    pa = analyze_manifest(m.data)
    r = pa.by_name("inc")
    assert r.inferred.describe() == "(customer_id)"
    # (chain, version, customer_id) is (customer_id) with two constants added: the same key
    assert [(d.verdict, d.detail) for d in r.declared] == [("proven", "")]
    assert pa.declared_issues() == []
    assert [(t.verdict, t.narrower) for t in pa.by_name("tab").tests] == [("proven", None)]


def test_a_declared_key_with_a_computed_column_is_still_wider():
    m = base()
    # MAX(day) follows from customer_id within a run, and changes from run to run: not the same key
    m.model("t", 'select \'eth\' as chain, customer_id, max(day) d, sum(amount) total from "db"."main"."raw_orders" group by 2',
            deps=["raw_orders"], materialized="incremental", config={"unique_key": ["chain", "customer_id", "d"]})  # fmt: skip
    (d,) = analyze_manifest(m.data).by_name("t").declared
    assert d.verdict == "narrower"
    assert "(customer_id)" in d.detail


def test_a_declared_key_coarser_than_the_grain_apart_from_constants():
    m = base()
    sql = 'select \'eth\' as chain, customer_id, day, sum(amount) total from "db"."main"."raw_orders" group by 2, 3'
    m.model("t", sql, deps=["raw_orders"], materialized="incremental", config={"unique_key": ["chain", "customer_id"]})
    (d,) = analyze_manifest(m.data).by_name("t").declared
    assert d.verdict == "coarser"
    assert "(customer_id, day)" in d.detail
