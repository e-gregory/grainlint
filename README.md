# grainlint

Static grain inference for SQL and dbt.

The *grain* of a dataset is its unique key: what one row stands for. grainlint reads a SQL
query, or all the queries of a dbt project, and works out the grain of each one from the
syntax tree and the grains of the tables it reads. Nothing is executed and no warehouse is
needed.

It tells you:

* the grain of every query, CTE and model, with several candidate keys where they exist;
* which joins **fan out** (one-to-many, many-to-many), which are **one-to-one**, and which
  have **unknown granularity** because a table has no known key;
* where a `SUM` or `AVG` **double counts** rows a fan-out join repeated;
* which dbt `unique` tests the SQL already proves, so they can be skipped;
* where a declared key (`unique_key`, a wider-than-needed test) does not match the query;
* which fan-outs are **intended**: they produce the grain the model declares.

```sql
with orders as (
  select * from raw.orders
  qualify row_number() over (partition by order_id order by updated_at desc) = 1
),
items as (
  select order_id, sku, sum(quantity) as quantity
  from raw.order_items
  group by order_id, sku
)
select o.customer_id, sum(o.amount) as revenue, sum(i.quantity) as units
from orders o
join items i on i.order_id = o.order_id
group by o.customer_id
```

```
$ grainlint sql revenue.sql --dialect snowflake
revenue.sql:1:6:   GL01 grain of orders: (order_id)  [ROW_NUMBER]
revenue.sql:5:1:   GL01 grain of items: (order_id, sku)  [GROUP BY]
revenue.sql:10:1:  GL01 grain: (customer_id)  [GROUP BY]
revenue.sql:10:23: GL05 SUM(o.amount) double counts: rows of o are repeated by the one-to-many (fan-out) join with i (line 12), so values of o can be aggregated several times within one group
revenue.sql:12:1:  GL02 fan-out join: i is not unique on (i.order_id) (its grain is (i.order_id, i.sku)); each left row can match several i rows
```

The same analysis runs in a browser [playground](#playground) that you can serve locally. It marks up
the SQL as you type. Here it is on another query:

![The playground's Query tab. A query joining orders to order_items and payments has both joins labelled as fan-outs and both sums labelled "double counts"; the panel on the right explains each finding.](docs/images/playground-double-count.png)

## Install

```
pip install -e .                 # the analyzer and CLI (needs only sqlglot)
pip install -e ".[dbt]"          # + dbt manifest support (jinja2)
pip install -e ".[sqlfluff]"     # + the SQLFluff plugin
pip install -e ".[dev]"          # + everything the tests need
```

Python 3.10 or newer.

## Command line

```
grainlint sql [files…]           # analyse SQL files, or stdin
grainlint dbt                    # analyse a dbt project from target/manifest.json
grainlint catalog -o grains.json # export every model's grain for editors and the SQLFluff plugin
```

Useful options for `sql`:

| option | |
|---|---|
| `--dialect snowflake` | any sqlglot dialect |
| `--catalog grains.json` | known tables and their keys (JSON or YAML) |
| `--manifest target/manifest.json` | take table grains from a dbt project |
| `--format text\|json\|annotate\|github` | `annotate` prints the SQL back with the grain as comments; `github` prints [pull request annotations](#pull-request-annotations) |
| `--changed-only BASE` | with `--format github`: only what changed against `BASE` |
| `--strict` | use no assumptions (see below) |
| `--grain "order_id, sku"` | the grain the result is meant to have; fan-out joins are judged against it (see [Declared grain](#declared-grain-intended-fan-outs)) |
| `--conventions dune` | assume the keys a naming convention gives undeclared tables (see below) |
| `--fail-on fanout` | exit 1 on a kind of finding: `fanout` (fan-outs reported as warnings, not intended or absorbed ones), `unknown-join`, `double-count`, `unknown-grain`, `redundant-test`, `declared`, `error` |
| `-v` | also report grain-preserving joins |

Tables can also be declared in the script itself: a `CREATE TABLE` with `PRIMARY KEY` or
`UNIQUE` constraints before the query is read as the catalog.

### Reading the output

A grain is a list of candidate keys: `(order_id) | (customer_id, order_date)`.

| notation | meaning |
|---|---|
| `(a, b)` | no two rows share `a, b` |
| `(a)?` | unique among rows where `a` is not NULL. This is what a dbt `unique` test checks |
| `(single row)` | at most one row |
| `(all columns)` | unique rows, from `DISTINCT` over an unknown column list |
| `unknown` | no key could be proven. It does not mean there is none |

The bracket after a key is its *basis*: the facts the proof used, such as `[ROW_NUMBER]`,
`[GROUP BY, test:stg_orders(order_id)]` or `[assume:hash]`.

| code | finding |
|---|---|
| GL01 | grain of a query or CTE |
| GL02 | fan-out join |
| GL03 | unknown-granularity join |
| GL04 | one-to-one join |
| GL05 | aggregate double counts after a fan-out join |
| GL06 | range join whose uniqueness is not proven |
| GL07 | something the analysis could not see |
| GL08 | a declared merge key (`unique_key`) may be NULL, so a MERGE re-inserts those rows |

A fan-out whose repeated rows the same SELECT groups away, with no `SUM`, `AVG` or `COUNT(x)`
reading them, is *absorbed*: shown as information, not as a warning. `GL05` covers `SUM`,
`AVG`, `COUNT(x)` and `COUNTIF`; `COUNT(*)` and anything `DISTINCT` are left alone.

A fan-out is judged against the keys grainlint knows. If a table has a second key that no
test or constraint declares, a join on it is reported as a fan-out until it is declared.

### Declared grain: intended fan-outs

A fan-out join is not a mistake when repeating rows is the point: an order-lines model joins
orders to their lines. What tells the two apart is the grain the result is meant to have. When
that grain is declared, every fan-out join is compared with it:

| | when | reported as |
|---|---|---|
| **matches** | the declared key is proven for the result, the rows this join produces are one per declared key, and they reach the result without being grouped or deduplicated on the way | `GL02`, information: `…; intended: the result is one row per (order_id, line_no), the declared grain (unique_key in config)` |
| **breaks** | the declared key identifies one row of the side the join repeats (and nothing in it comes from the other side), so the join is why the result is not one row per declared key | `GL02`, warning: `…; this breaks the declared grain (meta.grain): (order_id) identifies one row of o, and this join can repeat that row` |
| neither | anything else | as before |

A grain is declared, for a dbt model, by `unique_key`, by `meta: {grain: [...]}` (also
`primary_key`, `unique_key`), by a `primary_key` or `unique` contract constraint, or by a
uniqueness test on the model (`unique`, `dbt_utils.unique_combination_of_columns`,
`dbt_constraints.primary_key` / `unique_key`, …; a warn-only test counts, a test with a `where`
does not). For plain SQL it is `--grain "order_id, line_no"` (repeatable), `"grain"` in a
service request, and the *Declared grain* field of the playground.

This is a declaration of what the result is meant to be, checked against what the SQL does. It
is not a suppression, and there is no comment that silences a finding: a declaration the join
contradicts makes the finding more specific, not quieter. What it does not do:

* A declared key that is merely *not disproven* intends nothing. If the grain of the result is
  unknown (a table without a key upstream), its fan-outs stay warnings. Declaring keys upstream
  is what makes the declaration checkable.
* The grain a later `GROUP BY`, `DISTINCT` or `ROW_NUMBER() = 1` produces does not make the
  fan-out before it intended. Those rows were merged or dropped, which is where double counting
  and arbitrary picks come from. (A `GROUP BY` that merges nothing, because the joined rows are
  already one per declared key, is seen as such.)
* A key that the query makes up after the join (`ROW_NUMBER() OVER (…) AS id`) does not make the
  fan-out intended: it is unique whatever was joined. Neither does a key that a LEFT JOIN leaves
  NULL on unmatched rows, nor a fan-out whose repeated values a window aggregate adds up
  (`SUM(o.amount) OVER (…)`).
* `GL05` stays a warning whatever is declared: a grain says how many rows there should be, not
  that a value may be counted twice. So does a fan-out the `GROUP BY` absorbs stay information.
* A test never proves itself: the declared key has to follow from the SQL and the facts upstream.
* Matching one declaration does not excuse breaking another. A model with `meta.grain:
  customer_id` and a `unique` test on `payment_id` has declared two grains that disagree; the
  join that repeats customers is reported as breaking the first.

There is deliberately no `-- grain: (a, b)` header comment: `--format annotate` writes exactly
such comments from what it *inferred*, and reading them back as declarations would turn an
inference into an intent.

**Assumptions.** Four practical assumptions are on by default and named in the basis of every
key that needs one: a hash of a key does not collide (`assume:hash`), a cast keeps values
distinct (`assume:cast`), `a || '-' || b` keeps pairs distinct (`assume:concat`), and
`COALESCE(x, '<sentinel>')` does not collide with a real value (`assume:coalesce`). They are
what makes `dbt_utils.generate_surrogate_key` traceable. `--strict` turns them off.

**Convention packs.** A raw table has no test, so its grain is unknown and every join to it is
a `GL03`. Often the platform fixes the key by convention. A pack states such rules once, and
`--conventions <pack>` (or `vars: {grainlint: {conventions: [dune]}}` in `dbt_project.yml`)
assumes them:

```yaml
# conventions.yml             grainlint dbt --conventions conventions.yml
rules:
  - match: "raw_*.*_events"   # glob on <schema or dbt source name>.<table>
    unique: [[event_id]]      # unique where non-NULL, like a dbt unique test
    keys: [[batch, line_no]]  # unique with NULL counted as a value
    depends: {event_id: [occurred_at]}       # for rows whose event_id is not NULL
  - match: "*"
    scope: any                # every relation with these columns, CTEs included
    derived: {order_date: [order_month]}     # computed from it: holds for NULL too
```

The built-in pack `dune` covers Dune's decoded tables: `<project>_<chain>.<Contract>_evt_<Event>`
is one row per `(evt_tx_hash, evt_index)`, `…_call_<function>` per `(call_tx_hash,
call_trace_address)`, `<chain>.logs` per `(tx_hash, index)`, `<chain>.traces` per `(tx_hash,
trace_address)`, Solana `instruction_calls` and decoded calls per `(tx_id,
outer_instruction_index, inner_instruction_index)`; the block columns of a row follow from its
transaction, and `block_month` from `block_date` from `block_time`. With it a join to such a
table on the transaction alone is a `GL02` fan-out instead of a `GL03`, and a join on its whole
key is many-to-one. A join on columns the convention says nothing about (a pool address) stays
`GL03`: the row identity of a raw table tells nothing about its other columns.

These are assumptions about data grainlint cannot see, not proofs. A key or dependency taken
from a pack carries `convention:<pack>` in its basis, a test proven with its help lists it
among its assumptions, and `--strict` ignores every pack. No pack is used unless named.

## dbt

```
dbt parse                         # or any command that writes target/manifest.json
grainlint dbt --project-dir .
grainlint dbt --show redundant-tests
grainlint dbt --show double-counts --format markdown -o report.md
grainlint dbt --select fct_orders dim_customers --format json --with-sql
grainlint dbt --format github --changed-only origin/main   # annotations for a pull request
```

grainlint reads the DAG, the SQL and the tests from the manifest and analyses the models in
dependency order. The grain inferred for a model becomes a known fact for its children.
`unique`, `not_null` and `dbt_utils.unique_combination_of_columns` tests on upstream models
are taken as known grains, as are an incremental model's `unique_key` and a snapshot's keys.
Jinja is rendered offline (`ref`, `source`, `var`, `config`, `is_incremental`, project and
package macros); a compiled manifest is used as it is. Jinja inside `dbt_project.yml` vars is
rendered too, as dbt does (`"{{ env_var('START', '2024-01-01') }}"`).

There is no database, so a macro that asks one (`run_query`, `dbt_utils.get_column_values`,
`adapter.get_relation`, `adapter.get_columns_in_relation` on a relation whose columns are not
documented) gets an answer nobody gave. The rule is that such an answer never creates a fact:

* pasted into the SQL as a **value** (`where loaded_at > '{{ max_loaded_at }}'`) it is read as
  a constant whose value is not known;
* used to decide the **shape** of the SQL (a loop over the columns of a relation, a pivot over
  the values of a column, `{% if relation is none %}`) it makes the model `needs-database`:
  nothing is inferred from that render, and its grain is unknown to its children. Run
  `dbt compile` and point grainlint at that manifest to analyse it. A render that does not
  parse because of such a lookup is reported the same way, rather than as a parse error.

Documented columns (from the YAML) answer `get_columns_in_relation`. The macros every
Fivetran package builds its staging models from (`fivetran_utils.fill_staging_columns`,
`union_connections`, `union_data`) have stand-ins that need no answer: each expected column
is selected by name from the source table. `--assume-relations-exist` answers
`adapter.get_relation` with "it exists", which is what `dbt compile` finds in a loaded
warehouse; models rendered that way say so in their notes.

Tests switched off with `enabled: false` are not facts, so the grains they assert are
unknown; the report warns when a project has any. `--use-disabled-tests` takes them as facts.

Some projects write the grain of a model in its `meta`, which dbt itself ignores:

```yaml
models:
  - name: orders
    config:
      meta:
        grain: [order_id]        # or primary_key / unique_key; a single name works too
```

By default this is only checked against the inferred grain. `--trust-documented-grain` also
takes it as a fact for everything downstream, on models, sources and seeds. Text that names no
columns (`grain: one row per order`) is ignored, but a single word in `primary_key` or
`unique_key` is read as a column name. A note is not trusted when a fan-out join in the
model itself can repeat it (add a `unique` test if it does hold); the report lists such notes. Nothing verifies such a note, so a test that
follows only from one is `declared`, never redundant.

Each `unique` test gets a verdict:

| verdict | what to do |
|---|---|
| `proven` | the SQL and the upstream tests imply it. Safe to skip |
| `implied` | follows from another test on the same model. Keep one of the group |
| `declared` | restates an incremental `unique_key` the query does not prove, or rests on a trusted documented grain. Keep it |
| `unproven` | the test is doing real work. Keep it |
| `conditional` | has a `where` filter; not evaluated |

"Proven" follows the DAG: the proof may rest on the grain inferred from the SQL of an upstream
table, which holds as long as every row in that table was written by that SQL. A manual insert
or a backfill breaks it, and the downstream test is then the only check left. With
`--conservative-tests` a test counts as redundant only when its proof needs no such table: the
model's own SQL, upstream views, and upstream tests that still run.

A proven test can also be flagged *wider than needed* when a subset of its columns is already
unique. `unique_key`, `meta.grain` and model constraints are checked against the inferred
grain and reported when they are coarser or wider than what the query produces.

Fan-out joins are judged against these declared keys and against the model's uniqueness tests
(see [Declared grain](#declared-grain-intended-fan-outs)); the summary counts the fan-outs that
produce a declared grain and those that break one.

A declared key that nothing proves is `unknown` and not reported: most incremental models read
tables without a declared key. It is reported as `unproven` when the query shows how a
duplicate arises:

* the query contains a fan-out join;
* its rows are one per some finer identity whose columns are not selected, and nothing
  (`GROUP BY`, `DISTINCT`, `ROW_NUMBER() = 1`) reduces them: `select 'mine' as project,
  tx_hash, evt_index from all_trades`, when `all_trades` is unique on `(project, tx_hash,
  evt_index)`;
* the key holds within each branch of a `UNION ALL`, but no column tells the branches apart
  (a `ROW_NUMBER()` computed per branch and used as the key after the union).

A merge `unique_key` with a column that is a literal NULL in some branch (or that a convention
pack marks as nullable) is reported as `nullable` (`GL08`): a MERGE never matches a NULL key.

`docs/findings-gitlab.md` is what this found on GitLab's public dbt project (3,529 models).

## Pull request annotations

`--format github` (for `grainlint sql` and `grainlint dbt`) prints the findings as GitHub
Actions workflow commands, which GitHub shows as annotations on the lines of the diff:

```
::warning file=models/marts/fct_revenue.sql,line=12,col=27,title=GL05 Aggregate double counts after a fan-out join::SUM(o.amount) double counts: …
::notice file=models/marts/fct_revenue.sql,line=14,col=1,title=GL02 Fan-out join::fan-out join: i is not unique on (i.order_id) …
```

**Levels.** A pull request is the wrong place for a warning that is right half of the time, so
only findings that say the code contradicts itself are warnings there:

| level | findings |
|---|---|
| warning | `GL05` an aggregate double counts; `GL02` a fan-out that **breaks** the declared grain; `GL08` a declared merge key that may be NULL |
| notice | any other `GL02` fan-out the plain CLI warns about; `GL03` unknown-granularity joins; a declared key the SQL does not prove; a model that could not be analysed |
| not shown | what the CLI reports as information: grains, one-to-one and range joins, fan-outs that produce the declared grain or are absorbed by the `GROUP BY`. `--verbose` shows them as notices |

A fan-out in a model that declares no grain is a warning in the terminal and a notice here.
Without a declared grain nothing says whether repeating rows is the point of the model, and it
often is; a notice puts the fact next to the line without calling it a defect. Declaring the
grain is what turns it into either silence (the fan-out produces it) or a warning (it breaks it).

**Lines.** `grainlint sql` reports the lines of the file. A dbt model is analysed as compiled
SQL, so its lines are mapped back to the model file by aligning the two texts: a line Jinja
left alone, or changed in place (`{{ ref('x') }}` became a relation name), maps exactly. A line
that a macro or a loop generated has no line of its own in the file; the annotation is put on
the nearest line before it that does and ends with `(line approximate: this SQL is generated by
Jinja)`. A model that is one macro call has all its findings on that call. Declared-key
findings (`GL08`, "declared key not proven") sit on the line of the model file that mentions
`unique_key`, or on line 1 when the key is declared in YAML. Redundant-test verdicts are not
annotated: they are about YAML files grainlint does not read.

**Scope.** `--changed-only BASE` (alias `--diff-base`) compares the working tree with the merge
base of `BASE` and `HEAD` using `git diff`, and reports

* only files that changed;
* in a changed file, every **warning**, wherever it is. Grain is not local: editing a CTE or
  the config changes the cardinality of a join many lines further down, and these findings are few;
* in a changed file, a **notice** only when its own lines changed (for a join: the `JOIN` clause
  with its `ON` condition), or when its line is approximate and cannot be compared with the diff;
* in a changed file, that it could not be analysed or does not prove a declared key: any edit can
  be the cause;
* for a model whose entry in a YAML file changed, its warnings and its declared keys, even if the
  SQL file did not change: declaring a grain that a join breaks is reported on that pull request.

What this cannot show is a finding that the change causes in *another* file: a model
downstream whose join now fans out. Run without `--changed-only` (on the main branch, nightly)
for the whole picture. `--fail-on warning` exits 1 when a warning-level annotation was
reported, after the scope filter. With `--changed-only` the other kinds of `--fail-on` also count only
what was reported (`unknown-grain` and `redundant-test`: only changed files, or changed YAML entries of a model). GitHub displays at most 10 annotations of each level per
step, so warnings are printed first, and the log has all of them.

### GitHub Action

The repository is a composite action (`action.yml`). In a workflow of the dbt repository:

```yaml
# .github/workflows/grainlint.yml
name: grainlint
on: pull_request
permissions:
  contents: read
jobs:
  grainlint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4          # the default shallow checkout is enough
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      # writes target/manifest.json. No warehouse is needed, but dbt wants a profile: "my_profile" stands
      # for the `profile:` in your dbt_project.yml. Install your own adapter if your macros depend on it
      - run: |
          pip install dbt-core dbt-duckdb
          mkdir -p ~/.dbt
          echo 'my_profile: {target: ci, outputs: {ci: {type: duckdb}}}' > ~/.dbt/profiles.yml
          dbt deps && dbt parse
      - uses: e-gregory/grainlint@main
        with:
          command: dbt                     # or: sql, with files: "queries/*.sql"
          project-dir: .
          fail-on: warning                 # optional: fail the check on a warning-level annotation
          args: --conventions dune         # optional: anything else `grainlint dbt` takes
```

| input | default | |
|---|---|---|
| `command` | `dbt` | `dbt` or `sql` |
| `project-dir` | `.` | dbt project directory |
| `manifest` | `<project-dir>/target/manifest.json` | |
| `files` | | `sql`: files to analyse, separated by spaces; globs work, names with spaces do not |
| `changed-only` | `true` | report only what the pull request touches |
| `base-ref` | the pull request's base branch | what `--changed-only` compares with |
| `fail-on` | | `--fail-on` kinds, space separated |
| `args` | | further grainlint arguments |
| `install` | `true` | `pip install` grainlint from the action's checkout |

While this repository is private, a workflow in another repository can use the action only if
the repository's *Settings → Actions → General → Access* allows it.

## SQLFluff plugin

Installing grainlint registers a SQLFluff plugin with rules `GL01` to `GL06`, so the grain
and the join findings appear as inline lints in any editor that runs SQLFluff.

```ini
# .sqlfluff
[sqlfluff]
dialect = snowflake
templater = jinja          # or dbt

[sqlfluff:rules]
grainlint_manifest = target/manifest.json    # or: grainlint_catalog = grains.json
grainlint_strict = False

[sqlfluff:rules:grainlint.grain]
report_unknown_grain = True
report_subqueries = False
```

`GL01`, `GL04` and `GL06` are informational: they show inline and do not fail
`sqlfluff lint`. `GL02`, `GL03` and `GL05` do. `grainlint catalog` writes
the file `grainlint_catalog` expects, which is faster to load than a large manifest.

## Playground

`playground/` is a static site: a Monaco editor with the analyzer running in the browser
under Pyodide, and a lineage view of a dbt DAG.

* **Query** tab: type SQL and the grain appears next to each SELECT and CTE as you type; fan-out and
  unknown joins are underlined, with the explanation on hover. A *Declared grain* field says
  what the result is meant to be: a fan-out that produces it is shown as intended. A dbt project can be chosen
  as the catalog, so real table names resolve to real grains.
* **Lineage** tab: every model of a project with its grain, edges labelled by join
  cardinality, fan-out joins highlighted, and each model's SQL, tests and findings on click.
  Two projects are bundled: a small demo shop, and GitLab's project (4,995 nodes).

Aggregating items and payments to one row per order before joining them avoids the double
counting in the screenshot at the top of this page. Both joins are one-to-one, and the grain
of every CTE is labelled. This version returns one row per order, which can then be summed per
customer safely:

![The Query tab with the fixed query: both CTEs have grain (order_id), both joins are labelled one-to-one, and there are no warnings.](docs/images/playground-fixed.png)

The Lineage tab on the demo shop, with a deliberately buggy model selected. Red edges are the
fan-out joins:

![The dbt lineage tab: a graph of the demo project's models, each with its grain, and fan-out joins drawn in red. The panel on the right lists the three double-counted sums in order_revenue_buggy.](docs/images/playground-lineage.png)

To run it locally:

```
cd playground && npm ci && cd ..
python playground/build.py vendor      # Monaco, Pyodide, dagre and the Python sources -> playground/vendor/
python playground/build.py serve       # http://localhost:8765
python playground/build.py data --name mine --manifest path/to/manifest.json --title "My project"
python playground/build.py dist --out site/   # a self-contained copy to host anywhere
```

Everything is served from the site's own origin as plain files. Nothing is sent to a server:
the SQL you type is analysed in the page.

## How it works

Every query expression is given a type: its columns, candidate keys, functional
dependencies, NOT NULL columns and constants. Each SQL construct has a typing rule that
derives the type of its result. `GROUP BY g` yields key `g`. `ROW_NUMBER() … = 1` yields its
partition columns. A join starts from the pair of both keys and shrinks when the join
columns cover a key of one side. A projection keeps a key only if its columns, or columns
that determine them, are selected. `docs/typing-rules.md` states all the rules.

The rules are built to be sound: a reported key holds on every database that satisfies the
declared facts. When something cannot be proven the answer is `unknown`.

## Tests

```
pytest                                   # everything fast: about 1,200 tests, under two minutes
pytest -m "slow or not slow"             # + the dbt build and the long fuzz run
pytest tests/soundness -m slow           # the long fuzz run alone
pytest tests/realdata -m realdata        # a public dbt project built on real data (network)
python -m tests.replay.upstream          # download the replay benchmark's Spellbook and Cal-ITP SQL
python -m tests.replay                   # scorecard of the historical-bug replay benchmark
HYPOTHESIS_PROFILE=ci pytest             # fixed seeds, as in CI
```

The tests are layered, each layer checking the one below it from further away:

| layer | directory | what it checks |
|---|---|---|
| unit | `tests/unit` | the key/dependency algebra, the parser wrapper, diagnostics, lineage export. Includes model-based property tests: random rows, the facts true of them, and every derived fact checked against the rows |
| rules | `tests/rules` | each typing rule with examples that should and should not prove a key; fan-outs judged against a declared grain (`test_intent.py`) |
| soundness | `tests/soundness` | a DuckDB oracle. Every rule example is executed on random data and each claimed key is checked; join labels are checked by counting matches; a differential fuzzer generates random queries (`GRAINLINT_FUZZ_SEEDS`, `GRAINLINT_FUZZ_START`) |
| dbt | `tests/dbt` | manifest loading, Jinja rendering, test verdicts; an end-to-end run that builds the fixture project with dbt-duckdb and checks every inferred key against the built tables |
| interfaces | `tests/cli`, `tests/sqlfluff` | the CLI (GitHub annotations and `--changed-only` in a scratch git repository) and the plugin through SQLFluff's own linter |
| corpus | `tests/corpus` | 98 real models from GitLab's project: golden output, and metamorphic properties that need no expected answer (wrapping a query keeps its grain; hiding a fact never proves more) |
| replay | `tests/replay` | 73 maintainer-fixed duplicate-row bugs from Spellbook, Cal-ITP, Fivetran packages and bigquery-etl, replayed before and after each fix (15 held out from tuning). The SQL of 48 of them is downloaded, not included. A bug caught today must stay caught, and the fixed versions may not gain warnings; see `tests/replay/README.md` |
| real data | `tests/realdata` | a public dbt project (matsonj/nba-monte-carlo, real NBA and NFL data) built with dbt-duckdb: every inferred key, NOT NULL and dependency is checked on the built tables and on each CTE, and every join called many-to-one or one-to-one is run on the real inputs (`-m realdata`) |
| browser | `tests/browser` | the playground in headless Chromium with Playwright (`-m browser`, needs `playground/vendor`) |

`GRAINLINT_UPDATE_GOLDEN=1 pytest tests/corpus` regenerates the golden file after an
intended change. CI (`.github/workflows/ci.yml`) runs the fast layers on three Python
versions (the replay benchmark among them), the dbt and browser layers in their own jobs, the
linters, and nightly a fuzz run with fresh seeds and the real-data build.

## Linting and type checking

```
pip install -e ".[dev,lint]"             # ruff, mypy and pre-commit, pinned
pre-commit install                       # run the hooks below on every commit
ruff check .                             # lint (ruff check --fix . applies the safe fixes)
ruff format .                            # format; CI runs ruff format --check .
mypy                                     # mypy --strict on src/, a lighter profile on tests/
pre-commit run --all-files               # everything at once, as CI does
```

The rule selection, the rules switched off (each with its reason) and the mypy settings are
in `pyproject.toml`. A `# noqa` or `# type: ignore` names its code and says why.

## Limits

* Column types are not known, so some proofs rest on the named assumptions.
* Calendar logic is not modelled (`day_of_month = 1` on a date dimension).
* Right-nested joins, recursive CTEs, `PIVOT` and table functions (other than sequence generators) are reported as unknown.
* An unqualified column over several tables with unknown columns cannot be attributed, and no
  fact is derived from it. Qualifying columns, or providing a catalog, removes these.

## Licence

MIT, as declared in `pyproject.toml`. The GitLab SQL under `tests/corpus/gitlab` and the lineage data under
`playground/data/gitlab` derive from GitLab's MIT-licensed analytics project; see the
licence file next to the corpus. The Fivetran and bigquery-etl fixtures under `tests/replay` keep
the licences of their sources (Apache-2.0 and MPL-2.0). The SQL of Spellbook (BUSL-1.1 / GPL-3.0) and Cal-ITP
(AGPL-3.0) is not in this repository: the benchmark downloads it on request. See `tests/replay/README.md`.
