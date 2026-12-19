"""Check one SQL string against the data of a fuzz seed.  ``python -m tests.support.debug SEED "sql"``"""

import random
import sys

import duckdb

from grainlint import Analyzer, Catalog

from .fuzz import load, random_schema
from .oracle import check_query


def setup(seed: int):
    rng = random.Random(seed)
    tables = random_schema(rng)
    con = duckdb.connect()
    load(con, tables, rng)
    cat = Catalog.from_dict({t.name: t.spec() for t in tables if t.declared})
    return con, Analyzer(cat, "duckdb"), tables


if __name__ == "__main__":
    con, an, tables = setup(int(sys.argv[1]))
    sql = sys.argv[2]
    a = an.analyze(sql)
    print("grain:", a.grain, "| error:", a.error)
    for s in a.selects:
        print("  ", s.kind, s.name, "=>", s.rel.describe(), "| nn:", sorted(s.rel.props.notnull))
        for j in s.joins:
            print("      join", j.kind, j.cardinality, j.on, "lu", j.left_unique, "ru", j.right_unique)
    if "-v" in sys.argv:
        for fd in a.rel.props.fds:
            print("   fd", sorted(fd.lhs), "->", sorted(fd.rhs), "lax" if fd.lax else "", "nn" if fd.nn_rhs else "")
    for v in check_query(con, sql, a):
        print("  VIOLATION", v)
