"""The command line: exit codes, formats, and that it works as an installed entry point."""

from __future__ import annotations

import json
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
