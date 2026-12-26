# Typing rules

grainlint is a type checker whose types are *grains*. Every query expression gets a
relation type, and each SQL construct has a rule that derives the type of its result from
the types of its inputs. This document states those rules. `src/grainlint/props.py` is the
algebra (keys, dependencies, closure) and `src/grainlint/analyzer.py` applies it to a
sqlglot syntax tree.

The rules are meant to be **sound**: a key that grainlint reports holds on every database
state that satisfies the declared facts. They are not complete: `unknown` means "not
proven", never "not unique". The [testing](#how-the-rules-are-tested) section says how
soundness is checked.

## 1. Types

A relation type is

    R = ⟨ cols, K, F, N, C, Q ⟩

| part | meaning |
|---|---|
| `cols` | the output columns, and whether the list is complete (a `SELECT *` over an unknown table is *open*) |
| `K` | a set of candidate keys. The grain of the relation is this whole set |
| `F` | functional dependencies `X → Y` |
| `N` | columns that are never NULL |
| `C` | columns that hold one constant value |
| `Q` | conditional facts: "among rows where `c = v`, `X` is a key" (used for `WHERE rn = 1` written in an outer query, and for dbt snapshots) |

Keys and dependencies come in two strengths, the same distinction query optimizers make.

* A **strict key** `(a, b)`: no two rows agree on `a, b`, with NULL treated as an ordinary
  value. `GROUP BY`, `DISTINCT` and `ROW_NUMBER() = 1` produce strict keys.
* A **lax key** `(a, b)?`: no two rows agree on `a, b` *among rows where both are non-NULL*.
  This is what SQL `UNIQUE` and dbt's `unique` test check. A lax key whose columns are all
  in `N` is strict.
* A **strict dependency** `X → Y` holds for all rows; a **lax dependency** `X ~> Y` holds
  for rows where every column of `X` is non-NULL.

Special keys: `()` is the empty key (at most one row, shown as `(single row)`), and
`(all columns)` is the key `DISTINCT` gives a relation whose column list is open.

Every key carries a **basis**: the facts it was derived from, for example
`[ROW_NUMBER, test:stg_orders(order_id), assume:hash]`. The basis is what lets a reader
audit a claim, and what the dbt layer uses to tell a proof from a restatement.

### Derived judgements

* **Closure** `X⁺`: the columns determined by `X` under `F` and `C`. A lax dependency fires
  only when its left side is known non-NULL, either from `N` or because the question itself
  assumes it (a join `a = b` only matches non-NULL values).
* **Key test** `R ⊢ key(X)`: some `k ∈ K` has `k ⊆ X⁺`. The result is strict if `k` is
  strict or every column of `k` is non-NULL in the closure, otherwise lax.
* **Candidate keys over visible columns**: after a projection, keys are re-expressed over
  the columns that survive, by exchanging a hidden key column for a visible column that
  determines it and then dropping columns that are not needed. Keys are minimal.

## 2. Sources

    T-TABLE     catalog(t) = R
                ─────────────────
                Γ ⊢ t : R

    T-UNKNOWN   t ∉ catalog
                ─────────────────────────────────
                Γ ⊢ t : ⟨open, ∅, ∅, ∅, ∅, ∅⟩            grain unknown

    T-VALUES    Γ ⊢ SELECT <exprs> (no FROM) : single row
                Γ ⊢ VALUES (…),(…)           : keys only where the literal rows differ: each column
                                               whose constants are pairwise different; if there is
                                               none, each such pair of columns; else all of them

    T-CTE       a CTE or subquery in FROM has the type of its query; a recursive CTE is unknown

    T-CONVENTION  t ∉ catalog (or t is a dbt source)     a convention pack has a rule matching t's name
                  ──────────────────────────────────────────────────────────────────────────────────
                  Γ ⊢ t : ⟨open, K, F, N, ∅, ∅⟩     K, F, N as the rule states, basis `convention:<pack>`

**Constants.** A literal is a number, a string, `TRUE`/`FALSE`, `NULL`, a hex or byte string
(`0xAB`, `X'ab'`, `b'…'`), or a cast of one (`DATE '2024-01-01'`, `UINT256 '0'`, `'a'::varchar`).
T-VALUES and T-UNIONALL need two constants to be *different values*, and a different spelling
does not show that: `1` and `1.0`, `0xAB` and `0xab`, `CAST('1' AS INT)` and `CAST('01' AS INT)`,
`DATE '2024-1-1'` and `DATE '2024-01-01'` are equal. Two constants are provably different when
they are of one kind and

| kind | differ when |
|---|---|
| strings (also cast to an unbounded string type) | the text differs, compared case-sensitively and without trailing blanks |
| numbers, and integer-typed casts of digits | the numeric values differ (integers exactly, others as doubles) |
| hex strings | the digits differ, ignoring case and leading zeros |
| `DATE 'YYYY-MM-DD'`, `TIMESTAMP 'YYYY-MM-DD[ HH:MM:SS]'` in exactly that form | the text differs |
| booleans | one is `TRUE`, the other `FALSE` |

`NULL` differs from every other constant (a strict key counts NULL as a value). Constants of
different kinds (`1` and `'1'`), any other cast, and `TRY_CAST` (it may be NULL) are never
provably different. String comparison assumes the usual case-sensitive collation.

The catalog is filled from `CREATE TABLE` constraints in the same script, from a catalog
file, or from dbt (section 8). T-CONVENTION is an **assumption**: the pack says what the data
looks like and nothing checks it. It applies only when a pack is named (`--conventions`), and
never with `--strict`. A rule with `scope: any` states a dependency between columns by name
(`block_date → block_month`) for every relation that has them, CTEs and subqueries included.
`unique` gives lax keys, `keys` strict ones, `depends` lax dependencies, `derived` strict ones.

## 3. Filters: WHERE, HAVING, QUALIFY, JOIN … ON

A filter keeps keys and dependencies (a subset of a relation satisfies every key of the
relation) and adds facts from each top-level `AND` conjunct:

| conjunct | fact added |
|---|---|
| `c = <literal>` | `c` is constant and non-NULL |
| `a = b` | `a → b`, `b → a`, both non-NULL |
| `a IS NOT DISTINCT FROM b`, `EQUAL_NULL(a, b)`, `a = b OR (a IS NULL AND b IS NULL)` | `a → b`, `b → a`; nothing about NULL |
| `c IS NOT NULL`, or any comparison that rejects NULL | `c ∈ N` |
| `ROW_NUMBER() OVER (PARTITION BY P ORDER BY …) = 1` | `P` is a strict key |
| `rn = 1` where `rn` is such a row number from an inner query | the conditional fact fires: `P` is a key |
| `COUNT(*) OVER (PARTITION BY P) = 1` | `P` is a strict key |
| `flag`, `flag = TRUE`, `flag IS TRUE` where `flag` is `ROW_NUMBER() OVER (PARTITION BY P …) = 1 AS flag` from an inner query or an upstream model (also `rn = 1`, `rn <= 1`, `CASE WHEN rn = 1 THEN TRUE ELSE FALSE END`) | `P` is a strict key: the flag is TRUE on exactly one row per partition and never NULL. `NOT flag`, `flag = FALSE` and a flag under `OR` give nothing |
| `dbt_valid_to IS NULL` on a snapshot | the snapshot's `unique_key` is a key |

`OR`, `NOT` and anything else add nothing. `LIMIT 1` (and `TOP 1`) gives the empty key.

## 4. Expressions

For an expression `e` over columns `X`:

* deterministic `e` gives `X → e`; non-deterministic functions (`RANDOM`, `UUID`,
  `CURRENT_TIMESTAMP`, sequence values, `GROUPING`) give nothing;
* an **injective** `e` also gives `e → X`, so a key survives being rewritten. Exact cases:
  a bare column, `x + <literal>`, `-x`, and similar. Cases that need an assumption, each
  recorded in the basis:

| label | assumption |
|---|---|
| `assume:hash` | `MD5`, `SHA*`, `HASH` of a key do not collide (also Trino's `lower(to_hex(md5(to_utf8(x))))`; `to_utf8` itself is exactly injective) |
| `assume:cast` | a cast other than to `DATE`, `TIME` or `BOOLEAN` keeps values distinct |
| `assume:concat` | `a \|\| '-' \|\| b` with a literal separator keeps `(a, b)` pairs distinct |
| `assume:coalesce` | `COALESCE(x, '<sentinel>')` never collides with a real value of `x` |

  `assume:coalesce` is not made where the query itself writes the sentinel into `x`: if a CTE or
  subquery has `COALESCE(id, -1) AS k` (or `-1` in a CASE, a UNION branch or VALUES) and `k` can
  be NULL again after an outer join or a subtotal, `COALESCE(k, -1)` merges the two. This is seen
  within one statement, not across models, and not through a CTE that only a scalar subquery reads.

  A concatenation that returns NULL when a part is NULL (`||`, and `CONCAT` in BigQuery,
  Snowflake, Trino, Spark, MySQL) is injective only where it is non-NULL, so its key is lax
  unless every part is known non-NULL. `CONCAT_WS`, and `CONCAT` in PostgreSQL, DuckDB and
  SQL Server, skip NULL parts (`(NULL, 'b')` and `('', 'b')` collide): injective only when every
  part is non-NULL. A lax key is enough for a dbt `unique` test but not for a `MERGE`, which
  never matches a NULL key (`GL08`).

  `--strict` turns all four off. This is the pattern `dbt_utils.generate_surrogate_key`
  expands to, which is why most surrogate keys can be traced back to their natural key.
  The opposite direction needs no assumption: if `f(x)` is unique then `x` is unique.
* a set-returning function in the select list (`UNNEST`, `EXPLODE`, `FLATTEN`,
  `JSON_ARRAY_ELEMENTS`, …) multiplies rows, so the SELECT keeps no key;
* a windowed aggregate (`SUM(x) OVER (…)`) is a per-row value and not an aggregation: it
  does not collapse the query to one row.

## 5. Projection, DISTINCT, GROUP BY, windows

    T-PROJECT   R ⊢ key(X)     X ⊆ outputs (after exchanging hidden columns)
                ─────────────────────────────────────────────────────────────
                SELECT outputs FROM R  ⊢ key(X)

    T-STAR      `*` over a relation whose column list is open stands for its known columns and for
                every column of it the query names anywhere (`SELECT *, ROW_NUMBER() OVER (PARTITION
                BY k …)` shows that `k` exists), so a key over such a column is not lost

A key whose columns are not all selected, and cannot be exchanged for selected columns, is
lost. Dependencies and NOT NULL facts are restricted to the selected columns.

    T-DISTINCT  SELECT DISTINCT c₁ … cₙ FROM R  ⊢ strict key (c₁ … cₙ),  plus every key of R that survives

    T-GROUP     SELECT … FROM R GROUP BY g₁ … gₙ  ⊢ strict key (g₁ … gₙ)
                every aggregate a satisfies  (g₁ … gₙ) → a
                dependencies of R among grouping columns are kept, so the key shrinks:
                GROUP BY customer_id, customer_name  with customer_id → customer_name  gives (customer_id)

    T-AGG       an aggregate without GROUP BY gives the empty key (single row)

    T-SUBTOTAL  GROUP BY ROLLUP / CUBE / GROUPING SETS: no key, no dependency, no constant and
                no NOT NULL fact survives (subtotal rows put NULL into grouping columns)
                HAVING and QUALIFY can add facts about a grouping column again, but `b + 1 IS NOT NULL`
                then says nothing about b.
                If the grouping may name one expression in two ways, only DISTINCT and the NOT NULL of an
                aggregate such as COUNT(*) are claimed:
                `SELECT b AS p, b AS q … GROUPING SETS ((2), (b))` groups by p and q separately, so
                they are NULL in different rows. The same holds for a position next to a `*`, for
                grouping by a constant, and for grouping by an expression next to a
                part of it (`b + 1` and `b`, but not YEAR(d) and MONTH(d)).

    T-ROWNUM    ROW_NUMBER() OVER (PARTITION BY P ORDER BY …) AS rn   ⊢ strict key (P, rn)
    T-RANK      RANK / DENSE_RANK OVER (PARTITION BY P ORDER BY O)    ⊢ strict key (P, rank)
                only when (P, O) is already a strict key (no ties)
    T-RANK-PEERS  rank = RANK / DENSE_RANK OVER (PARTITION BY P ORDER BY O)   ⊢ (P, rank) → O  and  (P, O) → rank
                rows of one partition with the same rank are peers, and peers agree on every ORDER
                BY value (NULLs as equal). With a filter `rank = 1` (`<= 1`, or any one value) the rank
                is constant, so P → O: `QUALIFY DENSE_RANK() OVER (ORDER BY loaded_at DESC) = 1`
                makes `loaded_at` one value, and a key (id, loaded_at) shrinks to (id).
                ROW_NUMBER breaks ties arbitrarily and gives no such dependency.
    T-WINDOW-AGG  w = SUM / COUNT / MIN / MAX / AVG / COUNTIF (…) OVER (PARTITION BY P)   ⊢ P → w
                without ORDER BY and without a frame the aggregate is over the whole partition, so
                every row of a partition holds the same value (`MIN(dt) OVER ()` is a constant).
                With `x = MAX(x) OVER (PARTITION BY P)` in a filter this gives P → x, the "latest
                per group" filter: a key (P, x) shrinks to P. Not for a window with ORDER BY or a
                frame (a running total), nor for value functions (LAG, FIRST_VALUE, …).

`GROUP BY ALL` and positional `GROUP BY 1, 2` are resolved against the select list. A `*` or
`t.*` under `GROUP BY ALL` groups by every column it expands to: the result has the rows of
`SELECT DISTINCT` (with an aggregate, only that its rows are distinct survives: the aggregate
is not tied to grouping columns that cannot be named).

## 6. Joins

Start from the product: keys are the pairs `kₗ ∪ kᵣ`, dependencies are the union. Then the
join condition is applied as a filter (section 3). Reducing the result with the closure is
what makes keys shrink: when the right side is unique on the join columns, `kₗ` determines
`kᵣ` through the equalities, so `kₗ` alone is a key.

For the label, ask of each side: *can at most one of its rows match a given row of the other
side?* This is `key(join columns of that side)` evaluated in that side's own type, with the
join columns assumed non-NULL.

| right side unique | left side unique | cardinality | code |
|---|---|---|---|
| yes | yes | one-to-one | GL04 |
| yes | no / unknown | many-to-one: the left grain is preserved | — |
| no | yes | one-to-many (fan-out) | GL02 |
| no | no | many-to-many (fan-out) | GL02 |
| unknown | any | unknown-granularity join | GL03 |

"no" means the side has a known grain and the join columns do not cover any of its keys.
"unknown" means the side has no known key at all, or that all its keys are assumed by a
convention pack and the join columns (with what they determine) touch none of them: the row
identity of a raw table says nothing about a lookup on its other columns. A fan-out label is therefore a statement
about the *known* grain: if a table has a second key nobody declared, the join is reported
as a fan-out until that key is declared.

    T-INNER     keys: reduced kₗ ∪ kᵣ         N, C: union
    T-LEFT      the left side is preserved, the right side is NULL-extended:
                  right unique      ⇒ every left key is a key of the result
                  otherwise         ⇒ kₗ ∪ kᵣ
                  left unique       ⇒ every right key is a *lax* key of the result
                  a right-side dependency X → Y stays strict only if X contains a column that is
                  never NULL on a matched row; otherwise it becomes lax. Right-side constants are lost.
    T-RIGHT     the mirror image of T-LEFT. The cardinality is read from the side whose rows are kept.
    T-FULL      kₗ ∪ kᵣ (strict only if anchored by a NOT NULL column);
                both sides unique on the join columns ⇒ key (COALESCE(l.k, r.k))
                the merged column of FULL JOIN … USING (k) is COALESCE(l.k, r.k) whether or not the
                join is one-to-one, so the next USING (k) of a chain is an equality on it
    T-CROSS     kₗ ∪ kᵣ; a cross join with a single-row relation preserves the grain, and so does
                a single-row relation on the left of an inner or left join with no equality
                (`counts LEFT JOIN rows ON TRUE`): reported as information, not as a fan-out
    T-SEMI      EXISTS, IN (subquery), SEMI JOIN: a filter on the left side; its type is unchanged
    T-ANTI      NOT EXISTS, NOT IN, ANTI JOIN, and LEFT JOIN … WHERE r.key IS NULL: a filter;
                the fan-out of the join cannot reach the output
    T-RANGE     a join with only inequalities (BETWEEN valid_from AND valid_to) or ASOF:
                unique only if the ranges do not overlap, which is not provable here (GL06)
    T-LEAD      ...except when the ranges are consecutive by construction:
                  hi = LEAD(lo [, 1 [, default]]) OVER (PARTITION BY P ORDER BY lo [ASC])
                  (ties in (P, lo) only give empty ranges), and the join pins P by equalities
                  and tests one value v with  r.lo <= v AND v < r.hi
                  (or (v < r.hi OR r.hi IS NULL), the open-ended last range).
                Then each v falls in at most one range: the right side is unique (basis
                `LEAD validity range`). Not for a closed upper bound (v <= r.hi matches the
                boundary in two ranges), another offset, a descending order, or PARTITION /
                ORDER BY on other columns. The fact survives filters and projections, and is
                dropped by anything that can repeat rows (joins, set-returning functions).
    T-LEAD-PART ...and when the equalities do not pin P (a calendar joined to the ranges of every
                entity:  calendar c LEFT JOIN balances b ON b.day <= c.day AND c.day < b.next_day),
                each v still falls into at most one range *per partition*. For an inner or left
                join and every key kₗ of the left side, kₗ ∪ P is a key of the result: two rows with
                the same left row and the same P hold the one range of P that contains v, and an
                unmatched left row appears once. The join is still a fan-out (one left row, several
                partitions) and is labelled as one; what is new is the grain of its result.
    T-EXPLODE   LATERAL FLATTEN / UNNEST / LATERAL VIEW EXPLODE / a LATERAL subquery: row-expanding.
                The right side is computed *for each left row*, so what is known about it holds among
                the rows made from one left row: for keys kₗ of the left side and kᵣ of the right
                side (the generated index, a sequence element, the key of the subquery), kₗ ∪ kᵣ is
                a key. Its dependencies and its constants of unknown value say nothing across left
                rows and are dropped: WITH OFFSET numbers every array from 0, so the offset does not
                determine the element. NOT NULL facts and literal constants are kept.
                If the right side reads no column (UNNEST(SEQUENCE(1, 10))), or the left side has
                at most one row, it is one relation and the join is a product (T-CROSS).
    T-SEQUENCE  the elements of a generated sequence are pairwise different and never NULL:
                  SEQUENCE, GENERATE_SERIES, RANGE, GENERATE_ARRAY, GENERATE_DATE_ARRAY,
                  GENERATE_TIMESTAMP_ARRAY, ARRAY_GENERATE_RANGE  (the step is never 0: every
                  engine rejects it, so the values are strictly increasing or decreasing)
                so UNNEST(<sequence>) AS t(d), EXPLODE(<sequence>) and generate_series(…) AS g(d)
                have the strict key (d), basis `sequence`. The elements of ARRAY_DISTINCT(a) are
                different too (one of them may be NULL): key (d), basis `ARRAY_DISTINCT`.
                Only for a single array: UNNEST(a, b) pads the shorter one with NULLs.
    T-NESTED    a JOIN (b JOIN c ON …) ON …: reported as an unknown-granularity join

**Double counting (GL05).** Let `a` be a joined relation with key `K`, and `G` the grouping
columns. `SUM(a.x)`, `AVG(a.x)`, `COUNT(a.x)` or `COUNTIF(<condition on a>)` counts a row of
`a` at most once per group iff `K ∪ G` is a key of the joined, filtered relation. If it is
not, and a join repeated the rows of `a`, the aggregate is flagged. `COUNT(*)` counts the
joined rows, which is what it says; `COUNT(DISTINCT …)`, `MIN` and `MAX` are not affected by
repetition. None of these is flagged.

**Absorbed fan-outs.** A fan-out join in a SELECT with GROUP BY, where no `SUM`, `AVG`,
`COUNT(x)` or `COUNTIF` reads a side whose rows the join repeats, is the usual way to roll a
many side up (`orders JOIN items GROUP BY order_id` with `SUM(items.qty)`). It is still
labelled a fan-out, but reported as information (`absorbed`), and does not count as a
fan-out for `--fail-on fanout` or for a declared key's "the query contains a fan-out join".
An aggregate that reads the repeated side keeps the warning even when each row provably
appears once per group: summed into two groups, it is counted twice all the same. A date-spine join grouped by the spine's date is not flagged, because the
spine column is in `G`.

### Fan-outs and the declared grain

A fan-out join is a fact about the join. Whether it is a *problem* depends on what the result
is meant to be, which the SQL does not say. When a grain `D` is declared for the result (dbt:
`unique_key`, `meta.grain`, a constraint, a uniqueness test on the model; plain SQL: `--grain`),
each fan-out join `j` in a SELECT `S` is judged (`src/grainlint/intent.py`):

    I-MATCH    result ⊢ key(D)        S reaches the result        rows(S) ⊢ key(D ∩ from(S))
               no outer join pads D        no window aggregate adds up a side that j repeats
               ─────────────────────────────────────────────────────────────────────────────
               j is intended: information

    I-BREAK    result ⊬ key(D)    S reaches the result, S does not group or deduplicate    S ⊬ key(D)
               K a key of a side that j repeats        D⁺ ⊇ K        K⁺ ⊇ D        joined(j) ⊬ key(D)
               ─────────────────────────────────────────────────────────────────────────────
               j breaks the declared grain: warning, saying so

* **`S` reaches the result**: `S` is the final query, or a CTE or FROM-subquery read by a SELECT
  that reaches the result and neither groups, aggregates, `DISTINCT`s, `QUALIFY`s nor `LIMIT`s
  (branches of a `UNION ALL` count as their query; `UNION`, `EXCEPT`, `INTERSECT` do not pass rows
  on). So the rows of `S` arrive unmerged; a WHERE or a further join on the way is fine.
* **`rows(S)`** is the relation `S` returns when `S` does not group or deduplicate, and the
  joined and filtered rows *before* the `GROUP BY` / `DISTINCT` / `QUALIFY` when it does: a
  `GROUP BY D` proves `D` whatever was joined, and only one that merges nothing leaves the
  joined rows as they are.
* **`from(S)`** are the columns of `S` that `D` is read from, followed through the SELECTs between
  `S` and the result by lineage, not by name. `S` need not have every column of `D` (a literal that
  tells UNION ALL branches apart is added later); the ones it has must be a key. A column that `S`
  computes with a window function or a random function is not counted: `ROW_NUMBER()` is given
  to the joined rows, so it is unique whatever the join did. A model whose only declared key is
  such a number keeps its fan-out warnings.
* **no outer join pads `D`**: unless `D` is a key counting NULLs too, none of its columns is computed
  from the optional side of an outer join on the way. Every unmatched row has NULL there, so
  "one row per `D`" would say nothing about them. A key that is only not known to be free of NULLs
  (a `unique` test without `not_null` upstream) is accepted, and the message says "where that is not NULL".
* **no window aggregate**: `SUM(o.amount) OVER (…)`, in `S` or in a later SELECT that hands its rows
  on, counts `o.amount` once per copy however right the number of rows is. `GL05` does not look at
  windows, so the fan-out stays a warning. As for `GL05`, a product with
  a value of the lines (`SUM(i.qty * o.amount) OVER (…)`, a share of revenue) is a value of the line
  and does not count. The terms of a sum (`o.amount + i.qty`) and the results of a CASE are looked at
  one by one, in the SELECT of the window; the terms of an average are not. Conditions (CASE,
  FILTER) are ignored unless the CASE only counts. So a sum that is right because a condition, a `QUALIFY`
  or a `DISTINCT ON` kept one copy of each value stays a warning too.
* I-BREAK needs both directions: `D⁺ ⊇ K` (the declared key identifies one row of the repeated
  side) and `K⁺ ⊇ D` (every declared column follows from that row, so its copies agree on `D`),
  and `D` must not be a key of the rows right after `j` (then some later join is the one).
* With several declared keys, I-BREAK for any of them wins over I-MATCH for another: declarations
  that disagree are a finding.
* `result` is what the query proves; for an incremental dbt model, what both branches prove. The
  model's own tests are not used: a declaration does not prove itself.

Neither rule changes a key, a cardinality or a `GL05`. They change how one finding is reported,
which is why they are outside the soundness argument: I-MATCH never hides a join that makes the
declared key fail, because it requires the declared key to be proven. What it can hide is a
double count *across* SELECTs (the intended rows are also summed in a side CTE or a scalar subquery), which `GL05`
does not see with or without a declaration (section 11).

## 7. Set operations

    T-UNION      a UNION b      ⊢ strict key (all columns)
    T-UNIONALL   a UNION ALL b  ⊢ no key, unless the branches are disjoint by construction:
                 a set D of columns, each a non-NULL constant in every branch, whose tuples of
                 constants are pairwise provably different (section 2). Usually D is one column
                 ('orders' AS src); it can be several, none of which is enough alone:
                 ('uniswap', '2'), ('uniswap', '3'), ('sushi', '2'). The smallest D is used.
                 Then for each key k that holds in every branch, k ∪ D is a key.
    T-INTERSECT  keys of the left side and of the right side
    T-EXCEPT     keys of the left side

NOT NULL facts and constants survive a union only if they hold in every branch.

## 8. Name resolution

Grain inference depends on knowing which table a column belongs to. An unqualified name is
resolved in this order: a column of the single relation in scope; a column that exactly one
relation in scope is known to have; a SELECT alias, where the dialect allows lateral aliases
and no input column of that name exists. If several relations with unknown columns are in
scope the name stays unresolved (`GL07`, "cannot tell which table column x belongs to") and
no fact is derived from it. A qualified reference `t.x` anywhere in the query proves that an
input column `x` exists, which decides `QUALIFY … PARTITION BY x` in favour of the column
over a same-named alias.

## 9. Facts from dbt

`grainlint dbt` reads `manifest.json` and types the models in dependency order, so each
model's inferred grain is the catalog entry its children see.

| source | fact |
|---|---|
| `unique` test (also `dbt_expectations`, `dbt_constraints`, `elementary` equivalents) | lax key |
| `unique` + `not_null` on the same column | strict key |
| `dbt_utils.unique_combination_of_columns` | lax key on the combination |
| `not_null` test | `N` |
| model contract constraints (`primary_key`, `unique`) | facts only with `--trust-constraints`; otherwise checked like declarations |
| `meta.grain`, `meta.primary_key`, `meta.unique_key` naming columns (models, snapshots, seeds, sources) | checked like declarations; with `--trust-documented-grain` also a lax key, basis `meta:<model>(…)`. Not used when a named column is known not to exist, or when `grain` is a bare word that is no known column (it may be prose), or on a snapshot when it leaves out `dbt_valid_from` and `dbt_scd_id` (the table repeats it once per version), or when a fan-out join in the model itself (its full-refresh render) can repeat it |
| incremental model, merge strategy, `unique_key` | key of the table, basis `incremental merge on unique_key` when the batch query proves it, else `config:<model>.unique_key (not proven for a batch)`. Disable with `--no-trust-unique-key` |
| incremental model without a merge key | per-run keys do not carry over to the table |
| incremental model, a column that the full-refresh and the incremental render both write as the same literal | a constant (and NOT NULL) column of the table: the value is in the SQL, not in the data. A value fixed only within a run (`WHERE day = (SELECT MAX(day) …)`, `CURRENT_DATE`) has no literal and is not kept. Other dependencies of the batch query are not facts of the table |
| snapshot | `(unique_key, dbt_valid_from)`, `dbt_scd_id`, and `unique_key` among rows with `dbt_valid_to IS NULL` |
| tests with a `where` config | not used as facts (`conditional`) |
| tests with `enabled: false` | not used as facts (counted and warned about); facts with `--use-disabled-tests` |
| variants such as `incremental_unique_combination_of_columns` | not facts: they check only recent rows |

### Rendering without a database

`dbt parse` writes no compiled SQL, so the Jinja is rendered here, and whatever a macro asks
the database has no answer. **An answer nobody gave must not create a fact.**

    R-VALUE     an unknown answer pasted in as a value renders as a numbered placeholder, typed as
                a constant of unknown value: `c = <placeholder>` makes `c` constant and non-NULL in
                this run, and nothing else. Two placeholders are never known to be equal or to
                differ, so they do not make UNION ALL branches disjoint.

    R-SHAPE     an unknown answer that is iterated, measured, tested or compared decides the shape
                of the SQL (`{% for c in adapter.get_columns_in_relation(r) %}`, a pivot over
                `get_column_values`, `{% if adapter.get_relation(...) is none %}`).
                The model is `needs-database`: ⟨open, ∅, ∅, ∅, ∅, ∅⟩, and no finding is reported for it.
                In the incremental render of an incremental model it drops the model's keys.

    R-STANDIN   a macro whose result is known without the answer is replaced by SQL that can only
                claim less: `dbt_utils.star` is `*`; `fivetran_utils.fill_staging_columns` selects
                every expected column by name (in the compiled SQL an absent column is the constant
                NULL; read as an ordinary column, nothing is claimed about it);
                `fivetran_utils.union_connections` / `union_data` read the source relation (when it
                does not exist they compile to an empty relation, which satisfies every key).

Before this rule the fallback SQL was analysed as written: Fivetran staging models became
`select cast(null as …) as id, …`, every column a constant, every grain downstream
`(single row)`, and unique tests on models that fan out were reported as proven.
`tests/soundness/test_offline_render.py` builds each model from the SQL dbt would compile with
a database and checks the facts inferred offline against it.

A model's **known grain** is the inferred grain plus the tested and declared keys. Tests are
taken as facts for *downstream* models; for the model itself each test gets a verdict:

| verdict | meaning |
|---|---|
| `proven` | the model's SQL and its upstream facts imply the test. It cannot fail while the upstream tests pass, so it is safe to skip |
| `implied` | implied only together with another test on the same model. Of such a group, one test must stay |
| `declared` | restates an incremental `unique_key` the batch query does not prove. It is the only check of that key: keep it. Also any test that is `unproven` without `--trust-documented-grain` and follows with it: nothing else checks that claim. The project is analysed both ways to tell. Trusting one likewise never reports another declared key as wrong; what it says about joins (fan-out, a join that breaks a declared grain, double counting) is reported like any fact |
| `unproven` | the analysis cannot derive it. The test is doing real work |
| `conditional` | the test has a `where` filter and was not evaluated |

**Conservative mode** (`--conservative-tests`). The induction over the DAG treats the grain
inferred for an upstream model as a fact. For a view or an ephemeral model that is exact: it
is its SQL. For a table, an incremental model or a snapshot it assumes that every stored row
was written by that SQL. In conservative mode each model is typed a second time against a
catalog in which stored relations carry only the facts their own tests assert (no inferred
key, and no `unique_key`). A `proven` test is `independent` when that second typing proves it
too, and only independent tests are listed as redundant.

A proven test may also be marked **wider than needed**: a strict subset of its columns is
already a key, so the test would keep passing after the real key had broken.

Declared grains (`unique_key`, `meta.grain`, `meta.primary_key`, constraints) are compared
with the inferred grain: `proven`, `narrower` (a subset of the declared columns is already
unique), `coarser` (the query only proves a finer grain, so the declaration holds only if the
extra columns never vary), `unproven`, `nullable`, or `unknown`.

Constant columns do not make a declared key `narrower` or hide that it is `coarser`: a key
(`blockchain`, `tx_hash`, `evt_index`) on a model that selects `'ethereum' AS blockchain` is the key
(`tx_hash`, `evt_index`) under a longer name, written that way to have one shape across models.
It is `proven` when (`tx_hash`, `evt_index`) is, and compared with the grain without its constant
columns otherwise. The same holds for the *wider than needed* mark of a test. Only constants are
treated this way: a column the key determines in another way (`MAX(day)` per customer) can change
from run to run, which is what `narrower` is there to report.

`unknown` (no key of any kind could be proven) is not a finding: most incremental models read
tables nobody declared a key for. It becomes `unproven` when the query itself shows how two
rows can share the declared key. The analysis keeps three **remarks** for this. They are
explanations, never facts: nothing is derived from them.

    D-HIDDEN    the relation read first has key K (or the SELECT groups by K), some column of K is
                neither selected nor fixed by what is selected, and no key survives.
                Remark: "one row per K; the missing columns are not selected". It follows the rows
                through later SELECTs that add no key. When K is selected, what is unknown is
                whether a join repeats the rows, which is the join's finding, not this one.
                (`SELECT 'mine' AS project, tx_hash, evt_index FROM all_trades` with `all_trades`
                unique on (project, tx_hash, evt_index): other projects share the rest.)

    D-UNION     K is a key of every branch of a UNION ALL, and no column tells the branches apart.
                Remark: "K is unique within each of the n branches". If no key survives, the
                row identity is (K, branch), and the branch is not a column.
                (ROW_NUMBER() computed per branch and used as the key after the union.)

    D-NULL      a column is a literal NULL (in at least one UNION ALL branch), or a convention pack
                marks it `nullable`. In a merge `unique_key` it is reported as `nullable` (GL08)
                unless the query filters it NOT NULL.

A fan-out join in the query is named first; D-HIDDEN and D-UNION apply when there is none.

## 10. How the rules are tested

| layer | what it checks |
|---|---|
| `tests/unit` | the algebra by example and by model-based property tests: random rows, the facts that are true of them, a random weaker subset of those facts, and then every derived key and dependency is checked against the rows |
| `tests/rules` | one file per section above, each rule with positive and negative examples |
| `tests/soundness` | a DuckDB oracle. Every example query from `tests/rules` is executed on random data that satisfies the declared keys; a differential fuzzer generates random queries; join labels are checked by counting matches per row |
| `tests/corpus` | 98 real models: golden output and metamorphic properties (wrapping a query in a CTE keeps its grain, hiding a catalog fact never proves more, …) |
| `tests/dbt`, `tests/cli`, `tests/sqlfluff`, `tests/browser` | the packaging, end to end |

A rule change that makes a reported key false on some data is a bug, and the fuzzer exists to
find it. A rule change that reports `unknown` where a key exists is a missing feature.

## 11. Known limits

* `GL05` looks at one SELECT. A fan-out in a CTE whose rows a *later* SELECT sums is reported only as
  the fan-out (`GL02`); if that CTE also produces the declared grain of the result, the `GL02` is
  information and nothing points at the sum.
* Types of columns are not known, so facts that need them (a cast is lossless, a date column
  has no time part) are assumptions or are not derived.
* Calendar semantics are not modelled: `day_of_month = 1` does not make a date dimension
  unique per month.
* A filter is applied where it is written. A `WHERE` on the right side of a join does not
  change that join's label, although the grain of the result takes it into account. The
  exception is deduplication: a top-level `WHERE r.rn = 1` (or `rn <= 1`) on a ROW_NUMBER
  column of the joined `r`, or `WHERE r.is_latest` on a dedup flag of `r`, is read as written inside `r`, as long as no RIGHT or FULL join
  follows. On a LEFT JOIN that filter removes the unmatched rows, so the join is typed as an
  inner join.
* Right-nested joins, recursive CTEs, `PIVOT`/`UNPIVOT`, `MATCH_RECOGNIZE` and table
  functions other than the sequence generators are reported as unknown.
* Floating-point rounding is not modelled: `x + 1` is taken to be injective and the elements of
  `GENERATE_ARRAY(1e16, 1e16 + 3)` to be different, which doubles of that size are not.
* An array is known to have distinct elements only where it is written (`UNNEST(SEQUENCE(…))`),
  not when it arrives as a column (`SELECT SEQUENCE(…) AS days … CROSS JOIN UNNEST(days)`).
* Jinja is rendered offline. A macro the renderer cannot expand, or one whose output depends on
  what the database answers, makes the model unanalysed, not wrong (section 9). A test such as
  `{% if relation is none %}` on an unknown *value* cannot be seen; the calls that return
  relations and lists are covered, a scalar compared with `is none` is not.
