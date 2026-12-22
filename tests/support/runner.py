"""Run the fuzz oracle for a range of seeds.  ``python -m tests.support.runner 0 2000``"""

from __future__ import annotations

import random
import sys
import threading
import traceback

import duckdb

from grainlint import Analyzer, Catalog, Options

from .fuzz import QueryGen, load, random_schema
from .oracle import check_query


def run_seed(seed: int, options: Options | None = None, queries: int = 6) -> tuple[list[str], dict]:
    """Returns (failure descriptions, stats)."""
    rng = random.Random(seed)
    tables = random_schema(rng)
    con = duckdb.connect()
    load(con, tables, rng)
    cat = Catalog.from_dict({t.name: t.spec() for t in tables if t.declared})
    an = Analyzer(cat, "duckdb", options)
    gen = QueryGen(rng, tables)
    fails: list[str] = []
    stats = {"queries": 0, "invalid": 0, "keyed": 0, "errors": 0}
    for _ in range(queries):
        sql = gen.statement()
        watchdog = threading.Timer(20, con.interrupt)  # generated cross joins can run away
        watchdog.start()
        try:
            con.execute(f"create or replace temp table _result as {sql}")
        except duckdb.Error:
            stats["invalid"] += 1
            continue
        finally:
            watchdog.cancel()
        stats["queries"] += 1
        try:
            a = an.analyze(sql)
        except Exception:  # noqa: BLE001 - any crash is a finding, reported with its seed
            fails.append(f"seed {seed}: analyzer crashed\n{sql}\n{traceback.format_exc()}")
            continue
        if a.error:
            stats["errors"] += 1
            fails.append(f"seed {seed}: analysis error {a.error}\n{sql}")
            continue
        if a.rel.keys:
            stats["keyed"] += 1
        try:
            vs = check_query(con, sql, a)
        except (duckdb.ConversionException, duckdb.OutOfRangeException, duckdb.InvalidInputException):
            # a data-dependent runtime error (e.g. a cast evaluated in a different order): not a checkable query
            stats["queries"] -= 1
            stats["invalid"] += 1
            continue
        except duckdb.Error as e:
            fails.append(f"seed {seed}: oracle error {e}\n{sql}")
            continue
        if vs:
            # rule out engine bugs: the claim must also fail with the optimizer off
            try:
                con.execute("pragma disable_optimizer")
                vs2 = check_query(con, sql, a)
            except duckdb.Error:
                vs2 = vs
            finally:
                con.execute("pragma enable_optimizer")
            if not vs2:
                stats["engine_bug"] = stats.get("engine_bug", 0) + 1
                continue
            ddl = "; ".join(f"{t.name}{t.spec() or '(undeclared ' + str(t.cols) + ')'}" for t in tables)
            fails.append(
                f"seed {seed}: UNSOUND\n  schema: {ddl}\n  sql: {sql}\n  grain: {a.grain}\n  "
                + "\n  ".join(map(str, vs))
            )
    con.close()
    return fails, stats


def main(argv: list[str]) -> int:
    lo, hi = int(argv[0]), int(argv[1])
    strict = len(argv) > 2 and argv[2] == "strict"
    total = {"queries": 0, "invalid": 0, "keyed": 0, "errors": 0, "engine_bug": 0}
    nfail = 0
    for seed in range(lo, hi):
        fails, stats = run_seed(seed, Options.strict() if strict else None)
        for k in total:
            total[k] += stats.get(k, 0)
        for f in fails:
            nfail += 1
            if nfail <= 8:
                print(f)
                print("-" * 60)
    print(f"seeds {lo}..{hi}: {total}, failures={nfail}")
    return 1 if nfail else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
