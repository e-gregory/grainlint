# Replay benchmark: real duplicate-row bugs, before and after the fix

73 merged pull requests from public data projects whose stated purpose was to fix duplicate
rows, a fan-out join, double counting or a merge key that matched several rows. Each one is
replayed on the code just before the fix and just after it, and grainlint is scored on
whether it points at the bug before and stops pointing at it after.

```
python -m tests.replay.upstream        # once: download the Spellbook and Cal-ITP SQL (a few seconds, 21 MB)
python -m tests.replay                 # scorecard (about 30 s on 4 cores)
python -m tests.replay sb_9194 --show  # one case, every finding before and after
python -m tests.replay --update        # record the current verdicts in expected.json
pytest tests/replay                    # the regression test; prints the scorecard at the end
```

Without the download the 25 Fivetran and bigquery-etl cases run and the other 48 are left out; CI
always runs with it. After it, everything runs offline.

## What is here

| file | |
|---|---|
| `cases.yaml` | every case: source, pull request, the bug in one line, which models to analyse, and *locators*: where a finding about the bug has to be |
| `fixtures/<case>/` | the pre-fix and post-fix versions: `pre.json.gz`, `post.json.gz` (pruned dbt manifests) or `pre/*.sql`, `post/*.sql`. In the Spellbook and Cal-ITP manifests, references to upstream files stand in place of the SQL |
| `expected.json` | the verdicts grainlint reaches today, per case and configuration, and the number of post-fix alarms |
| `bench.py` | findings, scoring, scorecard, the command line |
| `fixture.py` | how a fixture is cut from a full manifest, and the check that it gives the same analysis |
| `upstream.py` | downloads the Spellbook and Cal-ITP SQL into `.upstream/` and fills it in |
| `fivetran_utils.sql` | stand-ins for the unlicensed fivetran_utils macros (see Licences) |
| `LICENSES/` | the licence texts of the code included here |

## Scoring

Findings are GL02 fan-outs, GL03 unknown-granularity joins, GL05 double counts, GL06 range joins,
GL08 nullable merge keys, declared `unique_key`s the SQL does not prove (DECL) and unique tests
reported as unproven (TEST). GL02, GL05, GL08 and DECL are *warnings*. A case is

* **caught** when a warning matches a locator on the pre-fix version and none does on the post-fix
  version (or the case sets `residual_ok`: the fix made the join safe for a reason grainlint cannot
  see, such as an upstream dedup, and says so in its `note`), and the post-fix version was analysed;
* **partial** when the warning stays after the fix, or there is only a weak signal at the locator
  (GL03, GL06, an absorbed fan-out, an unproven test);
* **missed** otherwise. Three Spellbook cases are `out_of_scope` (configuration or domain
  semantics) and have no locator.

*Post-fix alarms* are the warnings left on the post-fix version, minus those a `residual_ok`
locator excuses. The fixed code is believed correct for the bug, so they approximate false alarms,
though some are real problems the fix did not address.

Every case is scored with grainlint's defaults and with `--conventions dune` (which only changes
Spellbook cases). `test_replay.py` fails when a verdict drops (caught to partial or missed,
partial to missed) or a case gains post-fix alarms, and also when a case improves without
`expected.json` being updated, so that an improvement cannot be lost again unnoticed.

In CI the fast tests run on three Pythons on two-core runners, where the whole benchmark takes
minutes. There only Python 3.12 runs it whole; the others run a quick subset (default
configuration, without the five cases that type a large upstream project, about 3 s).
`GRAINLINT_REPLAY=full|quick` overrides this; locally the whole benchmark runs.

## Tuned and held-out cases

The 58 *tuned* cases were collected and scored before grainlint's real-world fixes
(the six pull requests of the `claude/fable-*` stack) and guided them. The 15 *held-out* cases
(`set: heldout`: 8 Spellbook, 3 Fivetran, 2 Cal-ITP, 2 bigquery-etl) were chosen, and their ground
truth written, by a separate agent before any of those changes, and scored only after the last.
**Do not use the held-out cases to tune grainlint**: look at their outcome after a change, not
while making it, or they stop measuring anything. Their locators were written from that ground
truth, not from grainlint's output.

## Sources

| source | cases (tuned + held-out) | how pre and post were captured |
|---|---|---|
| [duneanalytics/spellbook](https://github.com/duneanalytics/spellbook) | 28 + 8 | real checkouts of the merge commit's first parent and the merge commit, `dbt parse` of the affected subproject (dbt 1.12.8, Trino adapter) |
| [cal-itp/data-infra](https://github.com/cal-itp/data-infra) | 10 + 2 | the PR's model and macro files at the first parent and the merge commit, laid over a December 2026 `dbt parse` of the warehouse project (BigQuery): upstream models are current, not historical |
| Fivetran dbt packages ([stripe](https://github.com/fivetran/dbt_stripe), [quickbooks](https://github.com/fivetran/dbt_quickbooks), [twilio](https://github.com/fivetran/dbt_twilio), [hubspot](https://github.com/fivetran/dbt_hubspot), [qualtrics](https://github.com/fivetran/dbt_qualtrics), [amazon_selling_partner](https://github.com/fivetran/dbt_amazon_selling_partner), [unified_rag](https://github.com/fivetran/dbt_unified_rag), [amplitude](https://github.com/fivetran/dbt_amplitude), [microsoft_ads](https://github.com/fivetran/dbt_microsoft_ads), [zendesk](https://github.com/fivetran/dbt_zendesk)) | 15 + 3 | as Cal-ITP, over a December 2026 parse of each package (dummy BigQuery profile); bugs that need several unioned connections run with two `*_sources` |
| [mozilla/bigquery-etl](https://github.com/mozilla/bigquery-etl) | 5 + 2 | the query files at the first parent and the merge commit, analysed as SQL without a catalog |

A Stellar case (stellar/stellar-dbt-public #218) was examined but is not included: it is not a
grain bug (a SUM over a cumulative balance), and that repository has no licence.

A fixture keeps the selected models and their ancestors (SQL, config, dependencies), the
uniqueness and not-null tests on them, the sources they read and the macros their Jinja can
reach; descriptions, docs and other tests are dropped, and literal `VALUES` lists longer than
100 kB (static token lists) are cut to their first rows. `python -m tests.replay.fixture
<packs-dir> --clones <dir>` (full clones of `spellbook` and `data-infra` in `<dir>`; a new case names its
upstream `commits` in `meta.json`) rebuilds the fixtures from full pruned manifests and fails unless grainlint's analysis
of each fixture equals its analysis of the original, up to line numbers and whitespace.

## Licences

grainlint is MIT-licensed, and this repository only carries third-party code whose licence lets it
be passed on next to MIT code without conditions on the rest.

**Included**, under their own licences:

* **Fivetran packages**: Apache-2.0 (`LICENSES/Apache-2.0.txt`), as are the dbt-core, dbt-adapters,
  dbt-bigquery, dbt-trino, dbt-utils, dbt-date, dbt-expectations and spark-utils macros the
  fixtures carry. **fivetran/dbt_fivetran_utils has no licence**, so none of its code is
  included: its macros are replaced by `fivetran_utils.sql`, written for this benchmark, and the
  fixture check proves grainlint's analysis is unchanged by the swap.
* **bigquery-etl**: MPL-2.0 (`LICENSES/mozilla-bigquery-etl-MPL-2.0.txt`); the SQL files stay
  under the MPL. They are unmodified copies, except bqetl_9679: from its two files the
  `{% if is_init() %} … {% else %} … {% endif %}` branches were removed, keeping the `else` branch.

**Not included**, downloaded from the public repositories by `python -m tests.replay.upstream`:

* **[Spellbook](https://github.com/duneanalytics/spellbook)**: Business Source License 1.1, licensor Dune Analytics
  AS, which allows production use except in a "Data or Analytics Platform" and is not an open-source licence. Versions up to the 2025-04-09 licence update (cases sb_6557,
  sb_6631, sb_7083, sb_7143, sb_7783, sb_7894) have passed their change date and are now
  GPL-3.0-or-later; later ones change on 3 March 2027.
* **[Cal-ITP data-infra](https://github.com/cal-itp/data-infra)**: GNU AGPL-3.0.

What you download stays under those licences; `.upstream/` is ignored by git, do not commit it. The
fixtures of these 48 cases describe the projects without their models or macros: names of models, sources
and columns, keys, tests (with a handful of one-line `where` filters), project variables, dependencies,
and for each piece of SQL the path, git blob hash and character range it has upstream. `expected.json`
records only the model, line and code of their findings, because the messages quote join conditions.
`test_no_restricted_sql_in_fixtures` keeps it that way.

None of this test data is shipped in the grainlint package (`tests/` is not part of the wheel).
