"""``--format github``: workflow commands, levels, line mapping from compiled SQL, and the changed-lines scope."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from grainlint import Analyzer, Catalog
from grainlint.dbt import analyze_manifest
from grainlint.diagnostics import Diagnostic
from grainlint.github import (
    Annotation,
    Changes,
    LineMap,
    _yaml_entry,
    level_of,
    model_changed,
    overflow,
    parse_diff,
    project_annotations,
    render,
    select,
    sql_annotations,
)
from grainlint.intent import judge_fanouts, parse_grain
from tests.conftest import SHOP
from tests.dbt.mini import Mini

CAT = Catalog.from_dict(SHOP)

DOUBLE = """select o.customer_id, sum(o.amount) as revenue
from orders o
join order_items i
  on i.order_id = o.order_id
left join mystery m on m.k = o.customer_id
group by 1
"""


def found(sql: str, grain: str | None = None, **kw) -> list[Annotation]:
    a = Analyzer(CAT).analyze(sql)
    declared = parse_grain(grain or "", "--grain")
    if declared is not None:
        judge_fanouts(a, [declared])
    return sql_annotations(a, "q.sql", **kw)


# ------------------------------------------------------------------ commands
def test_a_command_is_level_properties_and_message():
    a = Annotation(
        "warning", "models/a.sql", 12, 27, "GL05 Aggregate double counts after a fan-out join", "SUM(x) double counts"
    )
    assert a.command() == (
        "::warning file=models/a.sql,line=12,col=27,title=GL05 Aggregate double counts after a fan-out join::SUM(x) double counts"
    )


def test_commands_escape_what_would_end_or_split_them():
    a = Annotation("notice", "dir,with/odd:name.sql", 3, None, "a: b, c", "100% of\nrows\r\n::warning::not a command")
    assert a.command() == (
        "::notice file=dir%2Cwith/odd%3Aname.sql,line=3,title=a%3A b%2C c::100%25 of%0Arows%0D%0A::warning::not a command"
    )
    assert "\n" not in a.command()


def test_an_approximate_line_has_no_column():
    a = Annotation("notice", "a.sql", 4, 9, "t", "m", exact=False)
    assert a.command() == "::notice file=a.sql,line=4,title=t::m"


# -------------------------------------------------------------------- levels
@pytest.mark.parametrize(
    "diag, level, verbose_level",
    [
        (Diagnostic("GL05", "warning", "m"), "warning", "warning"),
        (Diagnostic("GL08", "warning", "m"), "warning", "warning"),
        (Diagnostic("GL02", "warning", "m", intent="breaks"), "warning", "warning"),
        # a fan-out nothing was declared about: a warning in the terminal, a notice on a pull request
        (Diagnostic("GL02", "warning", "m"), "notice", "notice"),
        (Diagnostic("GL03", "warning", "m"), "notice", "notice"),
        (Diagnostic("GL07", "warning", "not analysed: x", kind="error"), "notice", "notice"),
        # information is not annotated unless asked for
        (Diagnostic("GL02", "info", "m", intent="matches"), None, "notice"),
        (Diagnostic("GL02", "info", "absorbed"), None, "notice"),
        (Diagnostic("GL01", "info", "grain: (a)"), None, "notice"),
        (Diagnostic("GL04", "info", "m"), None, "notice"),
        (Diagnostic("GL06", "info", "m"), None, "notice"),
        (Diagnostic("GL07", "info", "m"), None, "notice"),
    ],
)
def test_levels(diag, level, verbose_level):
    assert level_of(diag) == level
    assert level_of(diag, verbose=True) == verbose_level


def test_sql_annotations_of_a_query():
    got = [(a.level, a.code, a.line, a.end_line, a.title) for a in found(DOUBLE)]
    assert got == [
        ("warning", "GL05", 1, 1, "GL05 Aggregate double counts after a fan-out join"),
        ("notice", "GL02", 3, 4, "GL02 Fan-out join"),  # the JOIN clause runs to the end of its ON condition
        ("notice", "GL03", 5, 5, "GL03 Unknown-granularity join"),
    ]
    assert all(a.file == "q.sql" and a.exact for a in found(DOUBLE))
    assert [a.code for a in found(DOUBLE, verbose=True)] == ["GL01", "GL05", "GL02", "GL03"]


def test_a_fanout_that_breaks_the_declared_grain_is_a_warning_and_one_that_produces_it_is_silent():
    lines = "select o.order_id, i.line_no from orders o join order_items i on i.order_id = o.order_id"
    assert [(a.level, a.title) for a in found(lines)] == [("notice", "GL02 Fan-out join")]
    (a,) = found(lines, "order_id")
    assert (a.level, a.title) == ("warning", "GL02 Fan-out join breaks the declared grain")
    assert "this breaks the declared grain (--grain)" in a.message
    assert found(lines, "order_id, line_no") == []
    (a,) = [a for a in found(lines, "order_id, line_no", verbose=True) if a.code == "GL02"]
    assert (a.level, a.title) == ("notice", "GL02 Intended fan-out join")


def test_a_query_that_does_not_parse_is_a_notice():
    (a,) = found("select from where")
    assert (a.level, a.title, a.line) == ("notice", "GL07 Not analysed", 1)


# --------------------------------------------------------------------- lines
def test_identical_text_maps_to_itself():
    m = LineMap("a\nb\nc", "a\nb\nc")
    assert [m.to_raw(n) for n in (1, 3)] == [(1, True), (3, True)]
    assert m.to_raw(None) == (1, False)
    assert m.to_raw(0) == (1, False)


RAW = """{{ config(materialized='table') }}

with o as (
    select * from {{ ref('orders') }}
),
i as (select * from {{ ref('items') }})
select o.order_id, i.qty
from o
join i
  on i.order_id = o.order_id
"""


def test_lines_changed_in_place_and_lines_removed_map_exactly():
    rendered = RAW.replace("{{ config(materialized='table') }}\n", "\n").replace(
        "{{ ref('orders') }}", '"db"."main"."orders"'
    ).replace("{{ ref('items') }}", '"db"."main"."items"')  # fmt: skip
    m = LineMap(RAW, rendered)
    assert [m.to_raw(n) for n in range(1, 11)] == [(n, True) for n in range(1, 11)]
    # dbt strips the config line and the blank line after it: every line moves up by two
    compiled = "\n".join(rendered.split("\n")[2:])
    m = LineMap(RAW, compiled)
    assert [m.to_raw(n) for n in range(1, 9)] == [(n + 2, True) for n in range(1, 9)]


def test_lines_a_macro_generated_map_to_the_nearest_line_before_them_and_say_so():
    raw = "select *\nfrom t\n{{ joins() }}\nwhere x > 0\n"
    rendered = "select *\nfrom t\njoin a on a.k = t.k\njoin b on b.k = t.k\njoin c on c.k = t.k\nwhere x > 0\n"
    m = LineMap(raw, rendered)
    assert m.to_raw(2) == (2, True)
    assert {m.to_raw(n) for n in (3, 4, 5)} <= {(2, False), (3, False)}
    assert all(not m.to_raw(n)[1] for n in (3, 4, 5))
    assert m.to_raw(6) == (4, True)
    assert m.to_raw(99) == (1, False)


def test_a_model_that_is_one_macro_call_has_no_exact_line():
    m = LineMap("{{ trades('uniswap') }}", "select a\nfrom t\njoin u on u.k = t.k")
    assert [m.to_raw(n) for n in (1, 2, 3)] == [(1, False)] * 3


def test_a_line_inside_a_jinja_block_is_found_by_its_text():
    raw = "select a\nfrom t\n{% if is_incremental() %}\nwhere t.updated_at > (select max(updated_at) from {{ this }})\n{% endif %}\n"
    rendered = 'select a\nfrom t\n\nwhere t.updated_at > (select max(updated_at) from "db"."main"."m")\n\n'
    m = LineMap(raw, rendered)
    assert m.to_raw(4) == (4, True)


# ---------------------------------------------------------------------- diff
DIFF = """diff --git a/models/a.sql b/models/a.sql
index 1..2 100644
--- a/models/a.sql
+++ b/models/a.sql
@@ -3 +3 @@ with x as (
-  old
+  new
@@ -10,0 +11,3 @@
+a
+b
+c
@@ -20,2 +22,0 @@
-gone
-gone too
diff --git a/models/new.sql b/models/new.sql
new file mode 100644
--- /dev/null
+++ b/models/new.sql
@@ -0,0 +1,2 @@
+select 1
+from t
diff --git a/models/dead.sql b/models/dead.sql
deleted file mode 100644
--- a/models/dead.sql
+++ /dev/null
@@ -1,2 +0,0 @@
-select 1
-from t
"""


def test_parse_diff():
    assert parse_diff(DIFF) == {"models/a.sql": [(3, 3), (11, 13), (22, 23)], "models/new.sql": [(1, 2)]}
    assert parse_diff("") == {}


def test_touched():
    c = Changes("/repo", parse_diff(DIFF))
    assert c.touched("models/a.sql", 3)
    assert not c.touched("models/a.sql", 4)
    assert c.touched("models/a.sql", 9, 11)  # a span that reaches a changed line
    assert not c.touched("models/a.sql", 14, 21)
    assert c.touched("models/a.sql", 22)  # next to a deletion
    assert not c.touched("models/other.sql", 1)


# --------------------------------------------------------------------- scope
def ann(level, file, line, end=None, exact=True, code="GL02"):
    return Annotation(level, file, line, 1, "t", "m", code, end, exact)


def test_scope_of_changed_only(tmp_path):
    c = Changes(str(tmp_path), {"a.sql": [(10, 10)], "gen.sql": [(1, 1)]})
    got = select(
        [
            ann("notice", "a.sql", 10),  # on a changed line
            ann("notice", "a.sql", 30),  # not on one
            ann("notice", "a.sql", 8, 10),  # a join whose ON condition changed
            ann("warning", "a.sql", 50, code="GL05"),  # a warning anywhere in a changed file
            ann("warning", "b.sql", 1, code="GL05"),  # a file that did not change
            ann("notice", "gen.sql", 1, exact=False),  # cannot be placed: kept, the file changed
            ann("notice", "b.sql", 1, exact=False),
        ],
        c,
        str(tmp_path),
    )
    assert [(a.level, a.file, a.line) for a in got] == [
        ("warning", "a.sql", 50),
        ("notice", "a.sql", 8),
        ("notice", "a.sql", 10),
        ("notice", "gen.sql", 1),
    ]


def test_without_changes_everything_is_reported_warnings_first(tmp_path):
    got = select(
        [ann("notice", "b.sql", 1), ann("warning", "z.sql", 9), ann("notice", "a.sql", 5)], None, str(tmp_path)
    )
    assert [(a.level, a.file) for a in got] == [("warning", "z.sql"), ("notice", "a.sql"), ("notice", "b.sql")]
    assert render(got).count("\n") == 2


def test_more_annotations_than_github_shows():
    assert overflow([ann("notice", "a.sql", n) for n in range(10)]) is None
    note = overflow([ann("notice", "a.sql", n) for n in range(11)] + [ann("warning", "a.sql", 1)])
    assert note is not None
    assert "11 notices" in note
    assert "first 10" in note


GIT = shutil.which("git")


def git(cwd: Path, *args: str) -> None:
    subprocess.run([GIT or "git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
                   cwd=cwd, check=True, capture_output=True)  # fmt: skip


@pytest.fixture
def repo(tmp_path):
    if GIT is None:
        pytest.skip("git is not installed")
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.sql").write_text("select 1\nfrom t\nwhere x\n")
    (tmp_path / "b.sql").write_text("select 2\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_changes_since_a_base_are_committed_uncommitted_and_untracked(repo):
    git(repo, "checkout", "-qb", "feature")
    (repo / "sub" / "a.sql").write_text("select 1\nfrom t2\nwhere x\n")
    git(repo, "commit", "-qam", "edit")
    (repo / "b.sql").write_text("select 2\nfrom u\n")  # not committed
    (repo / "new.sql").write_text("select 3\n")  # not tracked
    c = Changes.since("main", str(repo / "sub"))
    assert c.files["sub/a.sql"] == [(2, 2)]
    assert c.files["b.sql"] == [(2, 2)]
    assert c.touched("new.sql", 1)
    assert Path(c.root).resolve() == repo.resolve()
    # the base moved on: only what this branch did counts (merge base), not what main did since
    git(repo, "checkout", "-q", "main")
    (repo / "main_only.sql").write_text("select 4\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main moves")
    git(repo, "checkout", "-q", "feature")
    assert "main_only.sql" not in Changes.since("main", str(repo)).files


def test_files_are_named_relative_to_the_repository(repo):
    (repo / "sub" / "a.sql").write_text("select 1\nfrom t2\nwhere x\n")
    c = Changes.since("HEAD", str(repo / "sub"))
    got = select([ann("notice", "a.sql", 2)], c, str(repo / "sub"))
    assert [a.file for a in got] == ["sub/a.sql"]
    # also without --changed-only: GitHub wants the path from the repository root
    got = select([ann("notice", "a.sql", 2)], None, str(repo / "sub"))
    assert [a.file for a in got] == ["sub/a.sql"]


def test_git_errors_are_value_errors(repo, tmp_path_factory):
    with pytest.raises(ValueError, match="git diff"):
        Changes.since("no-such-ref", str(repo))
    outside = tmp_path_factory.mktemp("not_a_repo")
    with pytest.raises(ValueError, match="rev-parse"):
        Changes.since("main", str(outside))


# ----------------------------------------------------------------------- dbt
ORDERS, ITEMS = '"db"."main"."orders"', '"db"."main"."items"'


def shop() -> Mini:
    m = Mini()
    m.source("raw", "orders")
    m.source("raw", "items")
    m.model("orders", 'select order_id, customer_id, amount from "raw"."raw"."orders"')
    m.unique("orders", "order_id")
    m.model("items", 'select order_id, line_no, qty from "raw"."raw"."items"')
    m.combo("items", ["order_id", "line_no"])
    return m


JINJA_MODEL = """{{ config(materialized='incremental', unique_key='customer_id') }}

-- revenue per customer
select
    o.customer_id,
    sum(o.amount) as revenue
from {{ ref('orders') }} o
join {{ ref('items') }} i
    on i.order_id = o.order_id
{% if is_incremental() %}
where o.order_id > 0
{% endif %}
group by 1
"""


def test_dbt_findings_sit_on_the_lines_of_the_model_file():
    m = shop()
    uid = m.model("revenue", JINJA_MODEL, deps=["orders", "items"], materialized="incremental",
                  config={"unique_key": "customer_id"})  # fmt: skip
    # what dbt compiles: no config line, no Jinja block, relation names for the refs; every line has moved
    compiled = ('-- revenue per customer\nselect\n    o.customer_id,\n    sum(o.amount) as revenue\n'
                f'from {ORDERS} o\njoin {ITEMS} i\n    on i.order_id = o.order_id\n\ngroup by 1')  # fmt: skip
    m.data["nodes"][uid]["compiled_code"] = compiled
    pa = analyze_manifest(m.data)
    assert [(j.line, j.cardinality) for j in pa.by_name("revenue").joins] == [(6, "one_to_many")]  # in the compiled SQL
    got = project_annotations(pa, "analytics")
    assert [(a.level, a.code, a.file, a.line, a.end_line, a.exact) for a in got] == [
        ("warning", "GL05", "analytics/models/revenue.sql", 6, 6, True),
        ("notice", "GL02", "analytics/models/revenue.sql", 8, 9, True),
    ]
    # the message's own line reference is a line of the file too, not of the compiled SQL
    assert "join with i (line 8)" in got[0].message
    assert JINJA_MODEL.split("\n")[7].startswith("join {{ ref('items') }}")
    # rendered offline (no compiled code in the manifest) the answer is the same
    m.data["nodes"][uid]["compiled_code"] = None
    again = project_annotations(analyze_manifest(m.data), "analytics")
    assert [(a.code, a.line, a.end_line, a.exact) for a in again] == [("GL05", 6, 6, True), ("GL02", 8, 9, True)]


def test_dbt_findings_in_generated_sql_are_marked_approximate():
    m = shop()
    m.macro("fanout", "{% macro fanout() %}select o.order_id, i.qty\nfrom {{ ref('orders') }} o\n"
                      "join {{ ref('items') }} i on i.order_id = o.order_id{% endmacro %}")  # fmt: skip
    m.model("generated", "-- built by a macro\n{{ fanout() }}\n", deps=["orders", "items"], compiled=False)
    (a,) = project_annotations(analyze_manifest(m.data))
    assert (a.level, a.code, a.file, a.exact, a.col) == ("notice", "GL02", "models/generated.sql", False, None)
    assert a.line in (1, 2)
    assert a.message.endswith("(line approximate: this SQL is generated by Jinja)")
    assert ",col=" not in a.command()


def test_dbt_declared_key_findings_sit_where_the_key_is_declared():
    m = shop()
    sql = ("-- lines\n{{ config(\n    materialized='incremental',\n    unique_key='order_id'\n) }}\n"
           f"select o.order_id, i.qty from {ORDERS} o\njoin {ITEMS} i on i.order_id = o.order_id\n")  # fmt: skip
    m.model("lines", sql, deps=["orders", "items"], compiled=False, materialized="incremental",
            config={"unique_key": "order_id"})  # fmt: skip
    m.model("by_meta", f"select o.order_id, i.qty from {ORDERS} o\njoin {ITEMS} i on i.order_id = o.order_id",
            deps=["orders", "items"], meta={"grain": "order_id"})  # fmt: skip
    got = {(a.file, a.code): a for a in project_annotations(analyze_manifest(m.data))}
    a = got["models/lines.sql", "DECL"]
    assert (a.level, a.line, a.title) == ("notice", 4, "Declared key not proven by the SQL")
    assert a.message.startswith("declared unique_key (order_id) is unproven: ")
    a = got["models/by_meta.sql", "DECL"]
    assert a.line == 1
    assert a.message.endswith("(declared outside this file, in the project's YAML)")
    # the join that breaks the declared grain is the warning
    a = got["models/lines.sql", "GL02"]
    assert (a.level, a.line, a.title) == ("warning", 7, "GL02 Fan-out join breaks the declared grain")


def test_dbt_nullable_merge_key_is_a_warning():
    m = shop()
    sql = ("{{ config(\n  unique_key=['order_id', 'line_no']\n) }}\n"
           "select order_id, line_no from {{ ref('items') }}\nunion all\n"
           "select order_id, cast(null as int) as line_no from {{ source('raw', 'orders') }}\n")  # fmt: skip
    m.model("merged", sql, deps=["orders", "items"], compiled=False, materialized="incremental",
            config={"unique_key": ["order_id", "line_no"], "incremental_strategy": "merge"})  # fmt: skip
    (a,) = [a for a in project_annotations(analyze_manifest(m.data)) if a.code == "GL08"]
    assert (a.level, a.line, a.title) == ("warning", 2, "GL08 Declared unique key may be NULL")
    assert "NULL on some rows" in a.message


def test_dbt_models_that_were_not_analysed_and_package_models():
    m = shop()
    m.model("broken", "select from where", deps=[])
    uid = m.model("vendored", f"select o.order_id, i.qty from {ORDERS} o join {ITEMS} i on i.order_id = o.order_id",
                  deps=["orders", "items"])  # fmt: skip
    m.data["nodes"][uid]["package_name"] = "some_package"
    got = project_annotations(analyze_manifest(m.data))
    assert [(a.level, a.title, a.file, a.line) for a in got] == [
        ("notice", "GL07 Not analysed", "models/broken.sql", 1)
    ]
    assert got[0].message.startswith("parse-error: ")


def test_unusual_file_names_settings_and_encodings_do_not_hide_a_change(repo):
    git(repo, "checkout", "-qb", "feature")
    names = ["café.sql", 'quo"te.sql', "with space.sql", "tab\there.sql", "b/x.sql"]
    (repo / "b").mkdir()
    for n in names:
        (repo / n).write_text("select 1\n")
    (repo / "notes.txt").write_bytes(b"caf\xe9\n")  # latin-1
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "names")
    (repo / "untracked é.sql").write_text("select 1\n")
    for setting in (("core.quotePath", "false"), ("diff.mnemonicPrefix", "true"), ("diff.noprefix", "true")):
        git(repo, "config", *setting)
        c = Changes.since("main", str(repo))
        assert {*names, "notes.txt", "untracked é.sql"} == set(c.files), setting


def test_content_that_looks_like_a_diff_header_is_content():
    diff = (
        "--- a/a.sql\n+++ b/a.sql\n@@ -1,2 +1,2 @@\n--- old\n-x\n+++ b/other.sql\n+@@ -1 +9 @@\n@@ -9 +9 @@\n-y\n+z\n"
    )
    assert parse_diff(diff) == {"a.sql": [(1, 2), (9, 9)]}


def test_a_base_that_looks_like_an_option_is_refused(repo):
    with pytest.raises(ValueError, match="not a revision"):
        Changes.since(f"--output={repo}/written", str(repo))
    assert not (repo / "written").exists()


def test_long_generated_sql_is_mapped_quickly():
    raw = "\n".join(["select", *(f"  {{{{ m({i}) }}}} as column_{i}," for i in range(300)), "from t"])
    rendered = "\n".join(["select", *(f"  sum(case when k = {i} then v end) as k_{i}," for i in range(5000)), "from t"])
    start = time.monotonic()
    lines = LineMap(raw, rendered)
    assert time.monotonic() - start < 10
    assert lines.to_raw(5002) == (302, True)
    assert lines.to_raw(3000) == (1, False)


YAML = """version: 2
models:
  - name: other
    description: x
  - description: one row per order
    name: lines
    config:
      meta: {grain: order_id}
    columns:
      - name: order_id

  - name: lines_2
"""


def test_a_key_declared_in_yaml_belongs_to_the_change_of_that_entry(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "s.yml").write_text(YAML)
    m = Mini()
    m.source("raw", "orders")
    m.model("orders", 'select order_id, amount from "raw"."raw"."orders"')
    m.unique("orders", "order_id")
    m.model("items", 'select order_id, line_no from "raw"."raw"."orders"')
    m.combo("items", ["order_id", "line_no"])
    m.model("lines", "select o.order_id, i.line_no from {{ ref('orders') }} o join {{ ref('items') }} i on i.order_id = o.order_id",
            deps=["orders", "items"], compiled=False, meta={"grain": "order_id"})  # fmt: skip
    for n in m.data["nodes"].values():
        if n.get("name") == "lines":
            n["patch_path"] = "p://models/s.yml"
    pa = analyze_manifest(m.data)

    def codes(first: int, last: int) -> list[str]:
        c = Changes(str(tmp_path), {"models/s.yml": [(first, last)]})
        return [a.code for a in select(project_annotations(pa, changes=c), c)]

    assert codes(8, 8) == ["GL02", "DECL"]  # its entry: the grain that the join breaks
    assert codes(5, 5) == codes(10, 10) == ["GL02", "DECL"]
    assert codes(3, 4) == codes(12, 12) == []  # another model's entry


@pytest.mark.parametrize(
    "text, lines",
    [
        # a source table of the same name comes first
        (
            "sources:\n  - name: raw\n    tables:\n      - name: lines\nmodels:\n  - name: lines\n    description: x\n",
            (6, 8),
        ),
        # so does a column of another model, and a semantic model
        ("models:\n- name: a\n  columns:\n  - name: lines\n- name: lines\n  meta: {}\nsources: []\n", (5, 6)),
        ("semantic_models:\n  - name: lines\nmodels:\n  - name: 'lines'  # note\n  - name: b\n", (4, 4)),
        # a comment does not end an entry, whatever its indentation
        ("models:\n  - name: lines\n# the keys\n    meta:\n      grain: x\n  - name: b\n", (2, 5)),
        ("models:\n  -\n    description: x\n    name: lines\n  - name: b\n", (2, 4)),
        # not found: the whole file
        ("models: [{name: lines}]\n", (1, 10**9)),
    ],
)
def test_the_yaml_entry_of_a_model(tmp_path, text, lines):
    (tmp_path / "s.yml").write_text(text)
    entry = _yaml_entry(str(tmp_path), "s.yml", "lines")
    assert entry is not None
    assert entry[1:] == lines


def test_hunks_with_context_lines():
    diff = (
        "--- a/a.txt\n+++ b/a.txt\n@@ -3,4 +3,4 @@\n-x\n+X\n 4\n 5\n-y\n+Y\n"
        "--- a/b.txt\n+++ b/b.txt\n@@ -3,3 +3,2 @@\n 3\n-z\n 5\n"
    )
    assert parse_diff(diff) == {"a.txt": [(3, 3), (6, 6)], "b.txt": [(3, 4)]}


def test_git_settings_that_join_hunks(repo):
    text = "".join(f"{n}\n" for n in range(1, 9))
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "numbers")
    git(repo, "config", "diff.interHunkContext", "5")
    (repo / "a.txt").write_text(text.replace("3", "three").replace("6", "six"))
    (repo / "b.txt").write_text(text.replace("4", "four"))
    assert Changes.since("HEAD", str(repo)).files == {"a.txt": [(3, 3), (6, 6)], "b.txt": [(4, 4)]}


def test_what_is_wrong_with_a_file_as_a_whole_is_reported_whatever_line_changed(tmp_path):
    c = Changes(str(tmp_path), {"a.sql": [(5, 5)]})
    broken, unproven, elsewhere = (ann("notice", f, 1) for f in ("a.sql", "a.sql", "b.sql"))
    broken.kinds, unproven.kinds, elsewhere.kinds = (frozenset([k]) for k in ("error", "declared", "error"))
    assert select([broken, unproven, elsewhere], c) == [broken, unproven]


def test_a_test_added_in_yaml_changes_the_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "s.yml").write_text(YAML)
    m = Mini()
    m.model("lines", "select 1 as order_id")
    next(iter(m.data["nodes"].values()))["patch_path"] = "p://models/s.yml"
    pa = analyze_manifest(m.data)
    r = next(iter(pa.models()))
    assert model_changed(pa, r, "", Changes(str(tmp_path), {"models/s.yml": [(8, 8)]}))
    assert not model_changed(pa, r, "", Changes(str(tmp_path), {"models/s.yml": [(3, 3)]}))
    r.node.package_name = "a_package"  # its YAML file is another one, of the same name
    assert not model_changed(pa, r, "", Changes(str(tmp_path), {"models/s.yml": [(8, 8)]}))


def test_a_stray_carriage_return_loses_no_later_file(repo):
    (repo / "a.sql").write_bytes(b"select 1\r\r\n  , 2\r\r\n  , 3\r\r\n")
    (repo / "z.sql").write_text("1\n2\n3\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "line ends")
    (repo / "a.sql").write_bytes(b"select 1\r\r\n  , 5\r\r\n  , 3\r\r\n")
    (repo / "z.sql").write_text("1\n2\nthree\n")
    assert Changes.since("HEAD", str(repo)).files == {"a.sql": [(2, 2)], "z.sql": [(3, 3)]}
