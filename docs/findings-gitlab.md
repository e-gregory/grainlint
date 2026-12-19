# Findings on GitLab's dbt project

grainlint was run on the GitLab Data Team's dbt project, the largest public dbt project
that could be reached from the build environment.

* **Source:** `transform/snowflake-dbt` of the public fork `gitlab.com/laplaudjose/analytics`
  at commit `0e2cd0fc01c97185d21e047a411286cedd43f3a7` (MIT licence, GitLab B.V.).
* **How:** `dbt parse` with placeholder environment variables to get `manifest.json`, then
  `grainlint dbt --manifest target/manifest.json`. No warehouse and no data were involved.
* **Size:** 3,529 models, analysed in 49 seconds. 4 models were not analysed (one is nested
  too deeply for the parser, three contain syntax sqlglot rejects).

Everything below is a static claim about the SQL. The examples were each checked by reading
the model's SQL by hand; none could be checked against data. Where a claim depends on
something the SQL does not show, that is said.

## Summary

| | |
|---|---|
| models with a known grain | 2,369 of 3,529 (67%) |
| … inferred from the SQL and upstream facts | 1,770 |
| … known only from a `unique` test | 525 |
| … known only from an incremental `unique_key` | 83 |
| … unknown | 1,151 |
| joins | 5,043 |
| … many-to-one (grain preserved) | 2,416 |
| … one-to-one | 449 |
| … fan-out (one-to-many 417, many-to-many 613, cross 60) | 1,090 |
| … unknown granularity | 788 |
| … row-expanding (flatten/unnest) 261, anti 29, range 10 | 300 |
| `unique` tests | 1,252 |
| … proven by static analysis | 517 (41%) |
| … implied by another test on the same model | 21 |
| … restating an incremental `unique_key` | 48 |
| … with a `where` filter, not evaluated | 46 |
| … not provable: the test is doing real work | 620 |
| declared `unique_key`s checked | 442: 315 proven, 91 with a finding, 36 unknown |

## 1. Unique tests the SQL already proves

517 of the 1,252 `unique` tests cannot fail as long as the tests upstream of them pass.
Skipping them changes nothing about what the project verifies.

| what the proof rests on | tests |
|---|---|
| a `ROW_NUMBER() … = 1` dedup, in the model or in an untested model upstream of it | 367 |
| nothing but tested upstream keys, carried through grain-preserving joins and projections | 93 |
| a `GROUP BY` | 41 |
| `DISTINCT`, `UNION`, or a `UNION ALL` of disjoint literal rows | 16 |

Many of these proofs pass through a surrogate key, and so through one of the four
injectivity assumptions (a hash does not collide, a cast keeps values distinct, …). With every
assumption switched off (`--strict`) 280 of the 517 are still proven. Separately, 204 of the
517 proofs pass through an incremental model somewhere upstream, and so rely on dbt's merge
keeping `unique_key` unique across runs.

Examples, read by hand:

| model | test | why it cannot fail |
|---|---|---|
| `clari_users_source` | `unique(user_id)` | ends in `QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id …) = 1` |
| `map_person_title_to_persona_group` | `unique(dim_crm_person_id)` | same pattern |
| `monthly_stage_usage_by_account` | `unique(dim_crm_account_id, snapshot_month)` | the final select is `GROUP BY` exactly those columns |
| `dim_amendment` | `unique(dim_amendment_id)` | a plain select from `prep_amendment`, which carries the same test |
| `dim_crm_user` | `unique(dim_crm_user_id)` | same, from `prep_crm_user` |
| `prep_charge`, `prep_charge_mrr`, `prep_charge_discount_application` | `unique(dim_charge_id)` | `prep_charge_base` is tested on it and every join after it is many-to-one |
| `fct_campaign` | `unique(dim_campaign_id)` | `sfdc_campaign_source(campaign_id)` is tested; only renames and many-to-one joins follow |

`grainlint dbt --show redundant-tests` prints the full list with the basis of each proof.

**Mutually implied tests (21).** Some models test two columns where each test is implied by
the other, for example `date_details_source` on `date_day` and `date_actual`, or `dim_license`
on `dim_license_id`, `license_md5` and `license_sha256`. One test per group must stay; the
others follow from it. grainlint reports these as `implied`, not `proven`, so that nobody
removes the whole group.

## 2. Tests that check less than they seem to

Seven tests are proven, and also wider than the real key: a strict subset of the tested
columns is already unique. Such a test keeps passing after the real key breaks.

| model | tested | already unique | checked by hand |
|---|---|---|---|
| `rpt_case_escalation` | `(case_id, dim_crm_account_id)` | `(case_id)` | yes. `prep_crm_case` is one row per case; the two joins after it (`dim_crm_user` on its key, an `arr` CTE grouped by account) are many-to-one |
| `dim_contact_email` | `(dim_contact_email_id, email)` | `(dim_contact_email_id)` | yes. The id is the surrogate key of `email`, and both carry their own `unique` test, so the combined test adds nothing |
| `wk_recent_completed_month_customers_and_arr_by_metric` | `(reporting_month, product_entity_id, product_tier, ping_deployment_type, metrics_path)` | `(metrics_path, product_entity_id, product_tier)` | yes. `reporting_month` is pinned to one value by the `WHERE`, and `ping_deployment_type` is determined by the entity within that month. The proof runs through two `GROUP BY ALL` CTEs and the tested key of the upstream mart |
| `prep_team_member_position`, `fct_team_member_position` | `(employee_id, team_id, valid_from)` | `(employee_id, valid_from)` | partly: the final dedup partitions by employee and date; the 300-line body was not traced in full |
| `wk_rpt_premium_ultimate_journey_transitions` | `(dim_crm_account_id, stage_name, entry_date)` | `(dim_crm_account_id, stage_name)` | not traced by hand |
| `wk_rpt_premium_ultimate_journey_all_events` | 5 columns | 4 of them (`source_type` is not needed) | not traced by hand |

## 3. Declared grains that do not match the query

Of 442 incremental `unique_key` declarations, 315 are proven by the batch query.

**Coarser than the query proves (32).** The query only guarantees a finer grain, so the
declared key is unique only if the extra columns never vary within it. Examples:

| model | `unique_key` | what the SQL proves |
|---|---|---|
| `dim_behavior_browser` | `dim_behavior_browser_sk` | `(dim_behavior_browser_sk, browser_engine)`: the model is `SELECT DISTINCT sk, name, versions, engine, language … GROUP BY 1..6`, and nothing ties `browser_engine` to the key |
| `dim_behavior_operating_system` | `dim_behavior_operating_system_sk` | the sk plus four descriptive columns |
| `summary_gcp_billing_source`, `detailed_gcp_billing_source` | `primary_key` | `(primary_key, uploaded_at)` |
| `snowflake_query_metering` | `query_id` | `(query_id, query_start_at, query_end_at)` |
| 9 snowplow event models (`fct_behavior_structured_event_*`, `rpt_product_navigation_base`, …) | `behavior_structured_event_pk` | `(behavior_structured_event_pk, behavior_at)` |

These are data assumptions the SQL does not enforce. Where two rows of one batch share the
declared key, a Snowflake `MERGE` either fails or keeps both. 14 of the 32 have a `unique`
test on the declared key, which is then the only thing checking it; 18 have none.

**Wider than the grain (1).** `prep_snowplow_page_views` declares
`unique_key = [page_view_id, page_view_start_at]`, while each batch is one row per
`page_view_id`. A page view that is reprocessed with a different start time is inserted
again and not replaced. The model's `unique(page_view_id)` test has a `where` filter, so it
only covers part of the table.

**Not provable (58).** 29 of them have no `unique` test at all: the key the merge relies on
is not checked by anything.

## 4. Fan-out joins and double counting

1,090 joins are labelled as fan-outs. A fan-out is not a bug in itself: most are deliberate
(a date spine, a flattening, a bridge table) and are followed by a `GROUP BY` or a dedup.
The rule that looks for damage is GL05: a `SUM` or `AVG` over a table whose rows were
repeated by a join, in a query whose grouping does not undo the repetition.

GL05 fires 112 times in 17 models. Read by hand, they sort into three groups.

**Looks real (1 model).** `mart_ping_instance`, CTE `license_subscriptions`:

```sql
SELECT dim_date.first_day_of_month AS reporting_month, …,
       MAX(fct_charge.mrr)       AS max_monthly_mrr,
       SUM(fct_charge.quantity)  AS quantity,
       SUM(fct_charge.mrr * 12)  AS arr
FROM dim_license …
INNER JOIN fct_charge ON …
INNER JOIN dim_date
  ON fct_charge.effective_start_month <= dim_date.date_day
 AND fct_charge.effective_end_month   >  dim_date.date_day
GROUP BY 1, 2, …, 23
```

`dim_date` has one row per day and the join has no `day_of_month = 1` condition, so each
charge appears once per day of each month it covers, and the group is the month. `quantity`
and `arr` are then summed about thirty times over. 29 other models in the project make the
same join with `AND dim_date.day_of_month = 1`; this one does not. Whether the two columns
are used downstream was not checked.

**Depends on a key nobody declared (11 models, 87 findings).** The join is safe if the other
table is unique on the join columns, and it very likely is, but no test says so:

| models | undeclared key |
|---|---|
| `fct_targets_actuals_daily_snapshot` (23 findings) | `prep_date.date_id`. `prep_date` is tested on `date_actual` and `date_day` only; `dim_date` has the `date_id` test |
| `rpt_retention_future_parent_account`, `rpt_delta_arr_parent_year_on_year`, `rpt_delta_arr_parent_quarter_on_quarter` | `(dim_crm_account_id, snapshot_date)` of `dim_crm_account_daily_snapshot` |
| `prep_recurring_charge_subscription_monthly` | `zuora_subscription_source.subscription_id` |
| `netsuite_budget_cogs_opex` | `(accounting_period_id, fiscal_calendar_id)` of `netsuite_accounting_periods` |
| `fct_license_utilization` | `prep_product_detail.dim_product_detail_id` |
| `rpt_gcp_billing_infra_mapping_day`, `mart_gcp_billing_line_item` | `infra_labels.source_primary_key`: one label row per billing line |
| `prep_marketo_activity` | `prep_crm_person.marketo_lead_id` |
| `rpt_fy27_planning_account_data` | one row per `dim_crm_account_id` in the model's own `base` CTE |

Adding the missing `unique` test both removes the finding and checks the assumption the
model already makes. For the last three rows the assumption is not obviously true, and a
duplicate would inflate the sums silently.

**False alarms from calendar logic (5 models, 23 findings).** `rpt_mgp_fy_targets`,
`pump_gainsight_metrics_monthly_paid` and `mart_product_usage_paid_user_metrics_monthly`
join a date dimension with `day_of_month = 1`. `rpt_pipeline_coverage_daily` and its
`_normalised_180_days` variant join CTEs keyed by a date *and* its fiscal quarter on the date
alone. grainlint does not model the calendar, so it cannot see that the filter leaves one
row per month, or that a date determines its quarter.

So GL05's precision here is low when counted by finding and reasonable when counted by what
to do: one probable bug, eleven models that lean on an untested key, five that need a
suppression or a calendar-aware rule.

**Unknown-granularity joins (788).** These join a table with no known key at all, mostly raw
sources and seeds without tests. `grainlint dbt --show unknown-joins` lists them; the tables
that appear most often there are the cheapest places to add a `unique` test.

## 5. A dedup that does not prove what it seems to

`prep_ptpl_scores_by_user` is tested on `(dim_marketing_contact_id, score_date)`, and
grainlint reports the test as not provable although the model deduplicates:

```sql
SELECT leads.lead_email AS email_address, …,
       ptpl_scores.score_date::DATE AS score_date
FROM sfdc_lead_source leads
INNER JOIN ptpl_scores ON ptpl_scores.lead_id = leads.lead_id
QUALIFY ROW_NUMBER() OVER (PARTITION BY email_address, score_date ORDER BY ptpl_scores.score DESC) = 1
```

In Snowflake, a name in `QUALIFY` that is both an input column and a select alias resolves to
the input column. The partition is by the raw `ptpl_scores.score_date`, and the output
exposes `score_date::DATE`. If the raw column carries a time, two rows for one email and day
survive. The test is the only thing guarding this, so it is correctly kept. This case was
first reported wrongly by grainlint (it trusted the alias); a metamorphic test on this corpus
caught that, and the resolution rule was fixed.

## A second, smaller check: Meltano's dbt packages

To see the tool on SQL written by other people in another style, it was also run on four
public dbt packages from Meltano (MIT): `gitlab.com/meltano/dbt-tap-salesforce`,
`dbt-tap-gitlab`, `dbt-tap-stripe` and `dbt-tap-zuora`, 68 models in all (Postgres dialect).
A fifth, `dbt-tap-zendesk`, does not parse with current dbt (two tests share a name).

* All 68 models were analysed without an error.
* These are staging packages over raw tables with few tests, so most grains are unknown, as
  they should be: 18 of 68 models have a known grain and 15 of 43 joins are unknown.
* `dbt-tap-zuora` has 8 `unique` tests, 2 of them provable: `zuora_subscription_xf(subscription_id)`
  is a plain select from a tested model, and `zuora_accounts_receivables(invoice_id)` joins
  invoices to accounts and twice to contacts, each on that table's tested key.
* `dbt-tap-gitlab`'s `gitlab_stats_per_project` joins issue statistics grouped by project
  *and milestone* to projects on `project_id` alone, which grainlint flags as a fan-out. Read
  by hand, the model named "per project" has a row per project and milestone. Whether that
  is intended is for its authors to say.

Running these found two things in grainlint itself, both fixed: the idiom
`a = b OR (a IS NULL AND b IS NULL)` was not read as a null-safe equality, which turned a
unique join into a reported fan-out; and the list of facts behind a key kept by an outer
join left out the facts that make the other side unique.

## Limits of this run

* Static only. "Cannot fail" means "follows from the SQL and the upstream tests", under
  `dbt build` semantics where a failing upstream test stops the run.
* Column types are unknown, so claims that pass through a cast or a hash are marked with the
  assumption they need. `--strict` drops them: 280 tests remain proven.
* 872 column references could not be attributed to a table (unqualified names over several
  tables with unknown columns). Facts that depend on them are not derived, which makes the
  analysis weaker there, not wrong.
* The project is a fork at one commit and may differ from GitLab's current code.
* GitHub-hosted projects (for example Mattermost's data warehouse) could not be fetched from
  the build environment, so the report covers GitLab's project and Meltano's packages only.
