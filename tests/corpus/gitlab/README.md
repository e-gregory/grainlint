# GitLab analytics corpus

98 models from the GitLab Data Team's dbt project, used as test data for
grainlint (`tests/corpus/test_gitlab_corpus.py`).

* **Origin:** `transform/snowflake-dbt` of the public fork
  `gitlab.com/laplaudjose/analytics`, commit `0e2cd0fc01c97185d21e047a411286cedd43f3a7`.
* **Licence:** MIT, copyright GitLab B.V. The licence text is in `LICENSE.md` next to this file.
* **What is stored:** for each model, the SQL after Jinja rendering (as grainlint analysed it),
  the model's path in the project, and the grain grainlint derived for each relation the SQL
  reads. Database names and salts come from placeholder environment variables
  (`SNOWFLAKE_PROD_DATABASE=PROD`, `SALT=x`, ...); no data, credentials or hostnames are included.
* **How it was chosen:** `tests/corpus/make_corpus.py` takes a fixed number of the smallest models
  in each category (double counting, each join cardinality, deduplication, set operations,
  redundant unique tests, declared grains that do not match, ...), plus three models named in
  the findings report. The `why` field of a case lists its categories.

`expected.json` is the golden output. Regenerate it with
`GRAINLINT_UPDATE_GOLDEN=1 pytest tests/corpus` after checking that every difference is intended.
