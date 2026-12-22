"""Every example in the rule tests, executed.

``tests/rules`` states what grain each SQL construct *should* produce.  Here
the same SQL strings are harvested from those files and run in DuckDB over
random data that satisfies the shop catalog; every key, dependency, constant
and NOT NULL fact inferred for the result must hold on the returned rows.  A
rule test can then no longer encode a plausible but wrong expectation.

Examples that DuckDB cannot run (other dialects, deliberately broken SQL,
tables that only exist in that test) are skipped; a floor on the number that
do run keeps the check from going quiet.
"""

from __future__ import annotations

import ast
import pathlib

import duckdb
import pytest

from grainlint import Analyzer, Catalog
from tests.conftest import SHOP
from tests.support.oracle import check_relation, q

RULES = pathlib.Path(__file__).resolve().parent.parent / "rules"
CAT = Catalog.from_dict(SHOP)
RUNTIME_ERRORS = (duckdb.ConversionException, duckdb.OutOfRangeException, duckdb.InvalidInputException)


def harvest() -> list[tuple[str, str]]:
    out: dict[str, str] = {}
    for path in sorted(RULES.glob("test_*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                sql = node.value.strip()
                if sql.lower().startswith(("select", "with", "(select", "from")) and " " in sql:
                    out.setdefault(sql, f"{path.stem}:{node.lineno}")
    return [(where, sql) for sql, where in out.items()]


def check(con, sql: str, a) -> list:
    """Materialise ``sql`` and check ``a`` against it.

    A table cannot hold two columns of one name or a column without a name,
    so the result is first given the column names grainlint reports: a
    repeated name keeps its first occurrence (as ``SELECT *`` over a join
    does in the analysis) and unnamed expressions are called ``_col_N``.
    Any other difference in the column list is left in place and reported.
    """
    names = [d[0].lower() for d in con.execute(sql).description]
    con.execute(f"create or replace temp table _raw as {sql}")
    actual = [r[0] for r in con.execute("select column_name from (describe _raw)").fetchall()]
    keep = [i for i, n in enumerate(names) if n not in names[:i]]
    claimed = list(a.rel.columns)
    if (
        not a.rel.open
        and len(keep) == len(claimed)
        and all(c == names[i] or c.startswith("_col_") for c, i in zip(claimed, keep, strict=True))
    ):
        cols = ", ".join(f"{q(actual[i])} as {q(c)}" for c, i in zip(claimed, keep, strict=True))
        con.execute(f"create or replace temp table _result as select {cols} from _raw")
    else:
        con.execute("create or replace temp table _result as select * from _raw")
    return check_relation(con, "_result", a.rel)


EXAMPLES = harvest()
_ran: set[str] = set()


def test_the_harvest_found_the_examples():
    assert len(EXAMPLES) >= 250, len(EXAMPLES)


@pytest.mark.parametrize("where, sql", EXAMPLES, ids=[w for w, _ in EXAMPLES])
def test_inferred_facts_hold_on_data(where, sql, shop_dbs):
    if ";" in sql.strip().rstrip(";"):
        pytest.skip("a script of several statements")
    a = Analyzer(CAT, "duckdb").analyze(sql)
    if a.error:
        pytest.skip(f"not analysed: {a.error}")
    ran = 0
    for con in shop_dbs:
        try:
            violations = check(con, sql, a)
        except RUNTIME_ERRORS:
            continue
        except duckdb.Error as e:
            pytest.skip(f"not runnable in DuckDB: {str(e).splitlines()[0][:120]}")
        ran += 1
        assert not violations, f"{where}\n{sql}\ngrain: {a.grain}\n" + "\n".join(map(str, violations))
    if not ran:
        pytest.skip("data-dependent runtime error on every data set")
    _ran.add(sql)


def test_most_examples_actually_ran():
    if len(_ran) == 0:
        pytest.skip("run together with the examples")
    assert len(_ran) >= 0.6 * len(EXAMPLES), f"only {len(_ran)} of {len(EXAMPLES)} examples ran in DuckDB"
