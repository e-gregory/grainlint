"""The command line: exit codes, formats, and that it works as an installed entry point."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from grainlint.cli import main
from tests.conftest import SHOP
from tests.dbt.mini import Mini

SQL = """with per_customer as (
  select o.customer_id, sum(o.amount) as revenue
  from orders o
  join order_items i on i.order_id = o.order_id
  group by 1
)
select c.customer_id, p.revenue
from customers c
left join per_customer p on p.customer_id = c.customer_id
left join mystery m on m.customer_id = c.customer_id
"""


@pytest.fixture
def files(tmp_path):
    (tmp_path / "catalog.json").write_text(json.dumps(SHOP))
    (tmp_path / "q.sql").write_text(SQL)
    (tmp_path / "ok.sql").write_text("select customer_id, count(*) n from orders group by 1\n")
    return tmp_path


def run(capsys, *argv) -> tuple[int, str]:
    code = main([str(a) for a in argv])
    return code, capsys.readouterr().out


def test_text_output_is_lint_style(files, capsys):
    code, out = run(capsys, "sql", files / "q.sql", "--catalog", files / "catalog.json")
    assert code == 0
    lines = out.strip().split("\n")
    q = str(files / "q.sql")
    assert lines[0] == f"{q}:1:6: GL01 grain of per_customer: (customer_id)  [GROUP BY]"
    assert [(line.split(": ")[0].rsplit(":", 2)[1], line.split(": ")[1].split(" ")[0]) for line in lines] == [
        ("1", "GL01"), ("2", "GL05"), ("4", "GL02"), ("7", "GL01"), ("9", "GL04"), ("10", "GL03"),
    ]  # fmt: skip


def test_verbose_adds_grain_preserving_joins(files, capsys):
    (files / "m.sql").write_text("select o.order_id from orders o join customers c on c.customer_id = o.customer_id")
    _, quiet = run(capsys, "sql", files / "m.sql", "--catalog", files / "catalog.json")
    _, loud = run(capsys, "sql", files / "m.sql", "--catalog", files / "catalog.json", "-v")
    assert "GL00" not in quiet
    assert "GL00 many-to-one join" in loud


def test_annotate_output_is_valid_sql_with_comments(files, capsys):
    from grainlint import analyze

    code, out = run(capsys, "sql", files / "q.sql", "--catalog", files / "catalog.json", "--format", "annotate")
    assert code == 0
    assert "-- grain of per_customer: (customer_id)  [GROUP BY]" in out
    assert "  -- !! GL02 fan-out join" in out
    # the annotations are comments: the annotated text analyses to the same result
    assert analyze(out, SHOP).grain == analyze(SQL, SHOP).grain
    assert [line for line in out[:-1].split("\n") if not line.lstrip().startswith("--")] == SQL.split("\n")


def test_json_output(files, capsys):
    code, out = run(capsys, "sql", files / "ok.sql", "--catalog", files / "catalog.json", "--format", "json")
    d = json.loads(out)
    assert code == 0
    assert d["grain"] == "(customer_id)"
    assert d["file"].endswith("ok.sql")
    assert d["diagnostics"][0]["code"] == "GL01"
    code, out = run(
        capsys, "sql", files / "ok.sql", files / "q.sql", "--catalog", files / "catalog.json", "--format", "json"
    )
    assert [x["grain"] for x in json.loads(out)] == ["(customer_id)", "unknown"]


@pytest.mark.parametrize("flag,file,expected", [
    ("fanout", "q.sql", 1), ("unknown-join", "q.sql", 1), ("double-count", "q.sql", 1), ("unknown-grain", "q.sql", 1),
    ("fanout", "ok.sql", 0), ("unknown-join", "ok.sql", 0), ("double-count", "ok.sql", 0), ("unknown-grain", "ok.sql", 0),
])  # fmt: skip
def test_fail_on_sets_the_exit_code(files, capsys, flag, file, expected):
    code, _ = run(capsys, "sql", files / file, "--catalog", files / "catalog.json", "--fail-on", flag)
    assert code == expected


def test_parse_error_is_reported_and_can_fail(files, capsys):
    (files / "bad.sql").write_text("select from where (")
    code, out = run(capsys, "sql", files / "bad.sql")
    assert code == 0
    assert "GL07 not analysed" in out
    code, _ = run(capsys, "sql", files / "bad.sql", "--fail-on", "error")
    assert code == 1


def test_stdin_and_dialect(monkeypatch, capsys):
    import io

    monkeypatch.setattr(
        sys, "stdin", io.StringIO("select * from t qualify row_number() over (partition by a order by b) = 1")
    )
    code, out = run(capsys, "sql", "--dialect", "snowflake")
    assert code == 0
    assert "<stdin>:1:1: GL01 grain: (a)  [ROW_NUMBER]" in out


def test_strict_flag(files, capsys):
    (files / "h.sql").write_text("select md5(order_id) k from orders")
    _, a = run(capsys, "sql", files / "h.sql", "--catalog", files / "catalog.json")
    _, b = run(capsys, "sql", files / "h.sql", "--catalog", files / "catalog.json", "--strict")
    assert "grain: (k)" in a
    assert "assuming" in a
    assert "grain: unknown" in b


def test_yaml_catalog(files, capsys):
    (files / "cat.yml").write_text("relations:\n  t:\n    columns: [id, v]\n    primary_key: [id]\n")
    (files / "t.sql").write_text("select id from t")
    _, out = run(capsys, "sql", files / "t.sql", "--catalog", files / "cat.yml")
    assert "grain: (id)" in out


# ------------------------------------------------------------------ dbt
@pytest.fixture
def manifest(tmp_path):
    m = Mini()
    m.seed("raw_orders", ["id", "customer_id", "amount"])
    m.seed("raw_pay", ["id", "order_id", "amount"])
    m.unique("raw_orders", "id")
    m.unique("raw_pay", "id")
    m.model("orders", 'select id as order_id, customer_id, amount from "db"."main"."raw_orders"', deps=["raw_orders"])
    m.unique("orders", "order_id")
    m.model("paid", 'select o.customer_id, sum(o.amount) total from "db"."main"."orders" o '
                    'join "db"."main"."raw_pay" p on p.order_id = o.order_id group by 1', deps=["orders", "raw_pay"])  # fmt: skip
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(m.data))
    return path


def test_dbt_summary(manifest, capsys):
    code, out = run(capsys, "dbt", "--manifest", manifest, "--show", "redundant-tests", "--show", "double-counts",
                    "--show", "fanout", "--show", "grain")  # fmt: skip
    assert code == 0
    assert "p: 2 models, 2 analysed" in out
    assert "unique tests: 1 total, 1 already proven by static analysis (1 without any assumption)" in out
    assert "orders: unique (order_id)  [test:raw_orders(id)]" in out
    assert "models/paid.sql:1: SUM(o.amount) double counts" in out
    assert "paid: (customer_id)  [inferred]" in out


def test_dbt_markdown_report_to_file(manifest, tmp_path, capsys):
    out_file = tmp_path / "report.md"
    code, out = run(capsys, "dbt", "--manifest", manifest, "--format", "markdown", "-o", out_file)
    text = out_file.read_text()
    assert code == 0
    assert out == ""
    assert text.startswith("# Grain report: p")
    for heading in ("## Unique tests the SQL already proves (1)", "## Aggregates that double count (1)",
                    "## Fan-out joins (1)", "## Grain per model"):  # fmt: skip
        assert heading in text
    assert "| `paid` | (customer_id) | inferred |" in text


def test_dbt_json_and_select(manifest, capsys):
    _code, out = run(capsys, "dbt", "--manifest", manifest, "--format", "json", "--select", "orders")
    d = json.loads(out)
    assert [n["name"] for n in d["nodes"] if n["resource_type"] == "model"] == ["orders"]


@pytest.mark.parametrize("flag,expected", [("redundant-test", 1), ("fanout", 1), ("double-count", 1), ("unknown-join", 0),
                                           ("declared", 0), ("error", 0)])  # fmt: skip
def test_dbt_fail_on(manifest, capsys, flag, expected):
    code, _ = run(capsys, "dbt", "--manifest", manifest, "--fail-on", flag)
    assert code == expected


def test_missing_manifest_is_a_clear_error(tmp_path):
    with pytest.raises(SystemExit, match="manifest not found"):
        main(["dbt", "--project-dir", str(tmp_path)])


def test_catalog_export_feeds_sql_analysis(manifest, tmp_path, capsys):
    cat = tmp_path / "grain-catalog.json"
    assert main(["catalog", "--manifest", str(manifest), "-o", str(cat)]) == 0
    capsys.readouterr()
    data = json.loads(cat.read_text())
    assert data["dialect"] == "duckdb"
    assert data["relations"]["orders"]["unique"] == [["order_id"]]
    q = tmp_path / "adhoc.sql"
    q.write_text("select o.order_id, p.total from orders o join paid p on p.customer_id = o.customer_id")
    _, out = run(capsys, "sql", q, "--catalog", cat, "-v")
    assert "GL01 grain: (order_id)" in out
    assert "GL00 many-to-one join" in out
    # the manifest can also be given directly
    _, out2 = run(capsys, "sql", q, "--manifest", manifest, "-v")

    def strip(t):  # provenance labels differ
        return [line.split("  [")[0] for line in t.splitlines()]

    assert strip(out2) == strip(out)
    assert "test:raw_orders(id)" in out2
    assert "declared:orders" in out


def test_installed_entry_point():
    p = subprocess.run(
        [sys.executable, "-m", "grainlint.cli", "--version"], capture_output=True, text=True, check=False
    )
    assert p.returncode == 0
    assert p.stdout.startswith("grainlint ")
    p = subprocess.run(
        [sys.executable, "-m", "grainlint.cli", "sql", "-"],
        input="select 1 as x",
        capture_output=True,
        text=True,
        check=False,
    )
    assert p.returncode == 0
    assert "GL01 grain: (single row)" in p.stdout


def test_conventions_flag(tmp_path, capsys):
    q = tmp_path / "q.sql"
    q.write_text("select s.evt_index from a_ethereum.P_evt_Swap s join ethereum.logs l on l.tx_hash = s.evt_tx_hash\n")
    _, plain = run(capsys, "sql", q, "--dialect", "trino")
    assert "GL03" in plain
    assert "GL02" not in plain
    code, out = run(capsys, "sql", q, "--dialect", "trino", "--conventions", "dune", "--fail-on", "fanout")
    assert code == 1
    assert "GL02" in out
    assert "(l.index, l.tx_hash)?" in out
    _, strict = run(capsys, "sql", q, "--dialect", "trino", "--conventions", "dune", "--strict")
    assert strict == plain
    with pytest.raises(SystemExit, match="unknown convention pack"):
        main(["sql", str(q), "--conventions", "nope"])


# ------------------------------------------------------------------ --grain
LINES = "select o.order_id, i.line_no, i.qty\nfrom orders o\njoin order_items i on i.order_id = o.order_id\n"


def test_grain_declares_what_the_result_is_meant_to_be(files, capsys):
    (files / "lines.sql").write_text(LINES)
    base = ("sql", files / "lines.sql", "--catalog", files / "catalog.json")
    code, out = run(capsys, *base, "--fail-on", "fanout")
    assert code == 1
    assert "intended" not in out
    # the fan-out produces the declared grain: reported, as information, and no longer a failure
    code, out = run(capsys, *base, "--fail-on", "fanout", "--grain", "order_id, line_no")
    assert code == 0
    assert "GL02 fan-out join" in out
    assert "intended: the result is one row per (order_id, line_no), the declared grain (--grain)" in out
    _, out = run(capsys, *base, "--grain", "order_id, line_no", "--format", "annotate")
    assert "-- GL02 fan-out join" in out
    assert "!! GL02" not in out
    # the fan-out breaks the declared grain: still a failure, and it says why
    code, out = run(capsys, *base, "--fail-on", "fanout", "--grain", "order_id")
    assert code == 1
    assert "this breaks the declared grain (--grain): (order_id) identifies one row of o" in out
    # several keys can be declared
    code, _ = run(capsys, *base, "--fail-on", "fanout", "--grain", "customer_id", "--grain", "(order_id, line_no)")
    assert code == 0
    _, out = run(capsys, *base, "--grain", "order_id, line_no", "--format", "json")
    d = json.loads(out)
    assert [(j["intent"], j["declared"], j["severity"]) for j in d["joins"]] == [("matches", "--grain", "info")]
    assert [x["intent"] for x in d["diagnostics"] if x["code"] == "GL02"] == ["matches"]


def test_fail_on_fanout_does_not_count_a_fanout_reported_as_information(files, capsys):
    # absorbed by the GROUP BY: information in the output, and not a failure (as in `grainlint dbt`)
    (files / "abs.sql").write_text(
        "select o.order_id, sum(i.qty) q from orders o join order_items i on i.order_id = o.order_id group by 1"
    )
    code, out = run(capsys, "sql", files / "abs.sql", "--catalog", files / "catalog.json", "--fail-on", "fanout")
    assert "absorbed by this SELECT's GROUP BY" in out
    assert code == 0


# ----------------------------------------------------------- --format github
DOUBLE = "select o.customer_id, sum(o.amount) as revenue\nfrom orders o\njoin order_items i\n  on i.order_id = o.order_id\ngroup by 1\n"


GIT = shutil.which("git")


def _git(cwd, *args):
    subprocess.run([GIT or "git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
                   cwd=cwd, check=True, capture_output=True)  # fmt: skip


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A git repository with a query, a clean one and a catalog committed on main; the tests run inside it."""
    if GIT is None:
        pytest.skip("git is not installed")
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "catalog.json").write_text(json.dumps(SHOP))
    (tmp_path / "queries").mkdir()
    (tmp_path / "queries" / "revenue.sql").write_text(DOUBLE)
    (tmp_path / "queries" / "lines.sql").write_text(LINES)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "checkout", "-qb", "feature")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.usefixtures("repo")
def test_github_format_prints_workflow_commands(capsys):
    code, out = run(
        capsys, "sql", "queries/revenue.sql", "queries/lines.sql", "--catalog", "catalog.json", "--format", "github"
    )
    assert code == 0
    assert out.strip().split("\n") == [
        (
            "::warning file=queries/revenue.sql,line=1,col=23,title=GL05 Aggregate double counts after a fan-out join::"
            "SUM(o.amount) double counts: rows of o are repeated by the one-to-many (fan-out) join with i (line 3), "
            "so values of o can be aggregated several times within one group"
        ),
        (
            "::notice file=queries/lines.sql,line=3,col=1,title=GL02 Fan-out join::fan-out join: i (order_items) is not unique "
            "on (i.order_id) (its grain is (i.line_no, i.order_id)); each left row can match several i rows"
        ),
        (
            "::notice file=queries/revenue.sql,line=3,col=1,title=GL02 Fan-out join::fan-out join: i (order_items) is not unique "
            "on (i.order_id) (its grain is (i.line_no, i.order_id)); each left row can match several i rows"
        ),
    ]


@pytest.mark.usefixtures("repo")
def test_github_format_fail_on_warning_and_declared_grain(capsys):
    base = ("sql", "queries/lines.sql", "--catalog", "catalog.json", "--format", "github", "--fail-on", "warning")
    code, out = run(capsys, *base)
    assert (code, out.count("::notice"), out.count("::warning")) == (0, 1, 0)  # an undeclared fan-out is a notice
    code, out = run(capsys, *base, "--grain", "order_id, line_no")
    assert (code, out) == (0, "")  # intended: nothing to say
    code, out = run(capsys, *base, "--grain", "order_id")
    assert code == 1
    assert out.startswith(
        "::warning file=queries/lines.sql,line=3,col=1,title=GL02 Fan-out join breaks the declared grain::"
    )
    code, out = run(capsys, *base, "--grain", "order_id, line_no", "-v")
    assert "title=GL02 Intended fan-out join::" in out
    assert "title=GL01 Grain (unique key) of the query::" in out


def test_changed_only_reports_what_the_branch_touched(repo, capsys, monkeypatch):
    base = ("sql", "queries/revenue.sql", "queries/lines.sql", "--catalog", "catalog.json", "--format", "github")
    assert run(capsys, *base, "--changed-only", "main") == (0, "")  # nothing changed yet
    # a change on an unrelated line of revenue.sql: its warning is reported wherever it is, its notice is not
    (repo / "queries" / "revenue.sql").write_text(DOUBLE + "-- a comment\n")
    code, out = run(capsys, *base, "--changed-only", "main", "--fail-on", "warning")
    assert code == 1
    assert [line.split(" ")[0] + " " + line.split("title=")[1].split(" ")[0] for line in out.strip().split("\n")] == [
        "::warning GL05"
    ]
    # a change to the ON condition of the join: the notice on the JOIN clause is reported too
    (repo / "queries" / "revenue.sql").write_text(DOUBLE.replace("  on i.order_id", "  on  i.order_id"))
    _git(repo, "commit", "-qam", "touch the join")
    code, out = run(capsys, *base, "--diff-base", "main")
    assert [line.split("title=")[1].split(" ")[0] for line in out.strip().split("\n")] == ["GL05", "GL02"]
    assert "lines.sql" not in out  # that file did not change
    # from a subdirectory the files are still named from the repository root
    monkeypatch.chdir(repo / "queries")
    code, out = run(
        capsys, "sql", "revenue.sql", "--catalog", "../catalog.json", "--format", "github", "--changed-only", "main"
    )
    assert out.count("file=queries/revenue.sql,") == 2


@pytest.mark.usefixtures("repo")
def test_fail_on_counts_what_the_change_reports(repo, capsys):
    base = ("sql", "queries/revenue.sql", "queries/lines.sql", "--catalog", "catalog.json", "--format", "github")
    kinds = ("--fail-on", "double-count", "--fail-on", "fanout", "--fail-on", "unknown-grain")
    assert run(capsys, *base, *kinds)[0] == 1
    (repo / "README").write_text("changed\n")
    assert run(capsys, *base, *kinds, "--changed-only", "main") == (0, "")  # the old findings are not this change's
    (repo / "queries" / "revenue.sql").write_text(DOUBLE + "-- a comment\n")
    assert run(capsys, *base, "--fail-on", "fanout", "--changed-only", "main")[0] == 0  # a notice elsewhere in the file
    assert run(capsys, *base, "--fail-on", "double-count", "--changed-only", "main")[0] == 1


@pytest.mark.usefixtures("repo")
def test_a_grain_column_the_result_does_not_have_is_pointed_out(capsys):
    main(["sql", "queries/lines.sql", "--catalog", "catalog.json", "--grain", "order_idd"])
    assert "queries/lines.sql: --grain (order_idd): the result has no column order_idd" in capsys.readouterr().err


@pytest.mark.usefixtures("repo")
def test_changed_only_needs_github_format_and_a_base_git_knows():
    with pytest.raises(SystemExit, match="--changed-only goes with --format github"):
        main(["sql", "queries/lines.sql", "--changed-only", "main"])
    with pytest.raises(SystemExit, match="--changed-only goes with --format github"):
        main(["dbt", "--manifest", "nowhere.json", "--changed-only", "main"])
    with pytest.raises(SystemExit, match="--changed-only no-such-ref: git diff"):
        main(["sql", "queries/lines.sql", "--format", "github", "--changed-only", "no-such-ref"])


def test_dbt_github_format_and_changed_only(repo, capsys):
    m = Mini()
    m.source("raw", "orders")
    m.source("raw", "items")
    m.model("orders", 'select order_id, customer_id, amount from "raw"."raw"."orders"')
    m.unique("orders", "order_id")
    m.model("items", 'select order_id, line_no, qty from "raw"."raw"."items"')
    m.combo("items", ["order_id", "line_no"])
    raw = ("select o.customer_id, sum(o.amount) as revenue\nfrom {{ ref('orders') }} o\njoin {{ ref('items') }} i\n"
           "  on i.order_id = o.order_id\ngroup by 1\n")  # fmt: skip
    m.model("revenue", raw, deps=["orders", "items"], compiled=False)
    m.model("lines", "select o.order_id, i.line_no\nfrom {{ ref('orders') }} o\njoin {{ ref('items') }} i on i.order_id = o.order_id\n",
            deps=["orders", "items"], compiled=False, meta={"grain": "order_id"})  # fmt: skip
    proj = repo / "analytics"
    (proj / "models").mkdir(parents=True)
    (proj / "target").mkdir()
    (proj / "dbt_project.yml").write_text("name: p\n")
    (proj / "target" / "manifest.json").write_text(json.dumps(m.data))
    for n in m.data["nodes"].values():
        if n.get("raw_code"):
            (proj / n["original_file_path"]).write_text(n["raw_code"])
    (repo / ".gitignore").write_text("target/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "the dbt project")
    code, out = run(capsys, "dbt", "--project-dir", "analytics", "--format", "github", "--fail-on", "warning")
    assert code == 1
    assert [(x.split(" ")[0], x.split("file=")[1].split(",title")[0], x.split("title=")[1].split("::")[0]) for x in out.strip().split("\n")] == [
        ("::warning", "analytics/models/lines.sql,line=3,col=1", "GL02 Fan-out join breaks the declared grain"),
        ("::warning", "analytics/models/revenue.sql,line=1,col=23", "GL05 Aggregate double counts after a fan-out join"),
        ("::notice", "analytics/models/lines.sql,line=1", "Declared key not proven by the SQL"),
        ("::notice", "analytics/models/revenue.sql,line=3,col=1", "GL02 Fan-out join"),
    ]  # fmt: skip
    # nothing changed since the last commit
    assert run(
        capsys,
        "dbt",
        "--project-dir",
        "analytics",
        "--format",
        "github",
        "--changed-only",
        "HEAD",
        "--fail-on",
        "warning",
    ) == (0, "")
    # one model edited (not yet committed): only it is reported
    (proj / "models" / "revenue.sql").write_text(raw + "-- note\n")
    code, out = run(
        capsys,
        "dbt",
        "--project-dir",
        "analytics",
        "--format",
        "github",
        "--changed-only",
        "HEAD",
        "--fail-on",
        "warning",
    )
    assert code == 1
    assert out.count("\n") == 1
    assert "file=analytics/models/revenue.sql,line=1,col=23,title=GL05" in out
    # -o is not used by this format, and the other formats are untouched
    code, out = run(capsys, "dbt", "--project-dir", "analytics")
    assert out.startswith("p: 4 models")


# ---------------------------------------------------------------- action.yml
def test_the_composite_action_is_well_formed_and_takes_inputs_through_the_environment():
    import re
    from pathlib import Path

    import yaml

    action = yaml.safe_load((Path(__file__).resolve().parents[2] / "action.yml").read_text())
    assert action["runs"]["using"] == "composite"
    assert {"command", "project-dir", "manifest", "files", "changed-only", "base-ref", "fail-on", "args"} <= set(
        action["inputs"]
    )
    for step in action["runs"]["steps"]:
        assert step["shell"] == "bash"
        # an input interpolated into a script is a script injection: they come in through env
        assert not re.search(r"\$\{\{", step["run"]), step["name"]
    env = action["runs"]["steps"][-1]["env"]
    assert all(re.fullmatch(r"\$\{\{ inputs\.[a-z-]+ \}\}", v) for v in env.values())
    assert {v.split(".")[1].split(" ")[0] for v in env.values()} <= set(action["inputs"])


def _action(cwd, tmp_path, **env):
    """Run the action's script with a ``grainlint`` that prints its arguments, one per line."""
    import os
    from pathlib import Path

    import yaml

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "grainlint").write_text('#!/bin/sh\nfor a; do echo "arg:$a"; done\n')
    (bin_dir / "grainlint").chmod(0o755)
    step = yaml.safe_load((Path(__file__).resolve().parents[2] / "action.yml").read_text())["runs"]["steps"][-1]
    full = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    full |= dict.fromkeys(step["env"], "") | {"GL_COMMAND": "sql", "GL_CHANGED_ONLY": "true", "GL_FILES": "*.sql"}
    full |= env | {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    p = subprocess.run(
        [shutil.which("bash") or "bash", "-c", step["run"]],
        cwd=cwd,
        env=full,
        capture_output=True,
        text=True,
        check=False,
    )
    return p.returncode, [x[4:] for x in p.stdout.split("\n") if x.startswith("arg:")], p.stdout


@pytest.mark.skipif(shutil.which("bash") is None or GIT is None, reason="needs bash and git")
def test_the_action_compares_with_the_base_the_pull_request_was_merged_with(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "a.sql").write_text("select 1")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "checkout", "-qb", "feature")
    (origin / "--help.sql").write_text("select 2")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "feature")
    _git(origin, "checkout", "-q", "main")
    _git(origin, "checkout", "-q", "--detach")
    _git(origin, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    _git(origin, "update-ref", "refs/pull/1/merge", "HEAD")
    _git(origin, "checkout", "-q", "main")
    (origin / "later.sql").write_text("select 3")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "the base moves on")

    def rev(cwd, name):
        return subprocess.run(
            [GIT or "git", "rev-parse", name], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    work = tmp_path / "work"  # what actions/checkout does by default
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "remote", "add", "origin", origin.as_uri())
    _git(work, "fetch", "-q", "--depth=1", "origin", "refs/pull/1/merge")
    _git(work, "checkout", "-q", "FETCH_HEAD")
    pr = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_BASE_REF": "main", "GITHUB_SHA": rev(work, "HEAD")}
    code, args, _ = _action(work, tmp_path, **pr)
    assert code == 0
    assert args[args.index("--changed-only") + 1] == rev(origin, "main~1")
    assert args[args.index("--") + 1 :] == ["--help.sql", "a.sql"]  # files, whatever their names look like
    # something else is checked out: the tip of the base branch
    code, args, _ = _action(work, tmp_path, **(pr | {"GITHUB_SHA": "0" * 40}))
    assert (code, args[args.index("--changed-only") + 1]) == (0, "origin/main")
    assert rev(work, "origin/main") == rev(origin, "main")
    code, _, out = _action(work, tmp_path, **(pr | {"GL_FILES": "nope/*.sql"}))
    assert code == 2
    assert "::error::grainlint: no file matches 'nope/*.sql'" in out
