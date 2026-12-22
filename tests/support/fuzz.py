"""Random schemas, data and queries for differential soundness testing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import random

    import duckdb


@dataclass
class Table:
    name: str
    cols: list[str]
    pk: list[list[str]] = field(default_factory=list)  # strict + not null
    strict: list[list[str]] = field(default_factory=list)  # strict, nullable
    unique: list[list[str]] = field(default_factory=list)  # lax
    not_null: list[str] = field(default_factory=list)
    declared: bool = True  # False: columns unknown to the catalog

    def spec(self) -> dict:
        if not self.declared:
            return {}
        return {"columns": self.cols, "primary_key": self.pk, "keys": self.strict, "unique": self.unique,
                "not_null": self.not_null}  # fmt: skip


def random_schema(rng: random.Random) -> list[Table]:
    tables = []
    for i in range(rng.randint(2, 4)):
        ncols = rng.randint(2, 5)
        cols = [f"{'abcdefgh'[i]}{j}" for j in range(ncols)]
        t = Table(f"t{i}", cols)
        r = rng.random()
        if r < 0.45:
            t.pk.append(rng.sample(cols, 1))
        elif r < 0.7 and ncols >= 2:
            t.pk.append(rng.sample(cols, 2))
        elif r < 0.8:
            t.strict.append(rng.sample(cols, rng.randint(1, min(2, ncols))))
        if rng.random() < 0.4:
            t.unique.append(rng.sample(cols, rng.randint(1, min(2, ncols))))
        if rng.random() < 0.3:
            t.unique.append(rng.sample(cols, 1))
        for c in cols:
            if rng.random() < 0.2:
                t.not_null.append(c)
        if rng.random() < 0.12:
            t.declared = False
        tables.append(t)
    return tables


def load(con: duckdb.DuckDBPyConnection, tables: list[Table], rng: random.Random) -> None:
    """Create and fill tables with data that satisfies exactly the declared constraints."""
    for t in tables:
        con.execute(f"create or replace table {t.name} ({', '.join(c + ' integer' for c in t.cols)})")
        domain = rng.choice([3, 4, 6, 12])
        pnull = rng.choice([0.0, 0.15, 0.35])
        rows: list[tuple] = []
        nn = set(t.not_null) | {c for k in t.pk for c in k}
        for _ in range(rng.randint(0, 30)):
            row = tuple(None if (c not in nn and rng.random() < pnull) else rng.randint(0, domain) for c in t.cols)
            rows.append(row)
        if rng.random() < 0.5:
            rows += rng.choices(rows, k=min(len(rows), 5)) if rows else []
        idx = {c: i for i, c in enumerate(t.cols)}
        kept: list[tuple] = []
        seen: dict[tuple, set] = {}
        for row in rows:
            ok = True
            for kind, keys in (("s", t.pk + t.strict), ("l", t.unique)):
                for k in keys:
                    val = tuple(row[idx[c]] for c in k)
                    if kind == "l" and any(v is None for v in val):
                        continue
                    if val in seen.setdefault((kind, tuple(k)), set()):
                        ok = False
            if not ok:
                continue
            for kind, keys in (("s", t.pk + t.strict), ("l", t.unique)):
                for k in keys:
                    val = tuple(row[idx[c]] for c in k)
                    if kind == "l" and any(v is None for v in val):
                        continue
                    seen[(kind, tuple(k))].add(val)
            kept.append(row)
        if kept:
            con.executemany(f"insert into {t.name} values ({', '.join('?' for _ in t.cols)})", kept)


class QueryGen:
    """Generates random DuckDB queries over ``tables``."""

    def __init__(self, rng: random.Random, tables: list[Table]):
        self.rng = rng
        self.tables = tables
        self.n = 0
        self.ctes: list[tuple[str, list[str]]] = []

    def fresh(self, p: str) -> str:
        self.n += 1
        return f"{p}{self.n}"

    # ---- top level
    def statement(self) -> str:
        self.ctes = []
        rng = self.rng
        parts = []
        for _ in range(rng.choice([0, 0, 1, 2])):
            sql, cols = self.query(1)
            name = self.fresh("cte")
            parts.append(f"{name} as ({sql})")
            self.ctes.append((name, cols))
        sql, _ = self.query(2)
        return ("with " + ", ".join(parts) + " " if parts else "") + sql

    def query(self, depth: int) -> tuple[str, list[str]]:
        rng = self.rng
        r = rng.random()
        if depth > 0 and r < 0.12:
            return self.setop(depth)
        return self.select(depth)

    def setop(self, depth: int) -> tuple[str, list[str]]:
        rng = self.rng
        n = rng.randint(2, 3)
        width = rng.randint(1, 3)
        op = rng.choice(["union all", "union all", "union all", "union", "except", "intersect"])
        branches = []
        names = [self.fresh("u") for _ in range(width)]
        disc = op == "union all" and rng.random() < 0.7
        for b in range(2 if op in ("except", "intersect") else n):
            sql, _cols = self.select(depth - 1, width=width, names=names)
            if disc:
                lit = b if rng.random() < 0.9 else 0
                sql = f"select {lit} as src, * from ({sql})"
            branches.append(sql)
        return f" {op} ".join(branches), (["src"] if disc else []) + names

    # ---- sources
    def source(self, depth: int) -> tuple[str, str, list[str]]:
        rng = self.rng
        alias = self.fresh("s")
        r = rng.random()
        if depth > 0 and r < 0.25:
            sql, cols = self.query(depth - 1)
            return f"({sql}) as {alias}", alias, cols
        if self.ctes and r < 0.45:
            name, cols = rng.choice(self.ctes)
            return f"{name} as {alias}", alias, cols
        t = rng.choice(self.tables)
        return f"{t.name} as {alias}", alias, list(t.cols)

    def expr(self, refs: list[str]) -> str:
        rng = self.rng
        a = rng.choice(refs)
        b = rng.choice(refs)
        r = rng.random()
        if r < 0.35:
            return a
        if r < 0.42:
            return f"{a} + 1"
        if r < 0.49:
            return f"cast({a} as varchar)"
        if r < 0.56:
            return f"cast({a} as varchar) || '-' || cast({b} as varchar)"
        if r < 0.62:
            return f"coalesce({a}, -1)"
        if r < 0.67:
            return f"md5(cast({a} as varchar))"
        if r < 0.72:
            return f"case when {a} > 2 then 1 else 0 end"
        if r < 0.76:
            return f"{a} is null"
        if r < 0.8:
            return f"nullif({a}, 0)"
        if r < 0.84:
            return str(rng.randint(0, 3))
        if r < 0.88:
            return f"{a} % 2"
        if r < 0.92:
            return f"coalesce(cast({a} as varchar), '_x_') || '-' || coalesce(cast({b} as varchar), '_x_')"
        if r < 0.96:
            return f"coalesce({a}, {b})"
        return f"{a} - {b}"

    def predicate(self, refs: list[str]) -> str:
        rng = self.rng
        a, b = rng.choice(refs), rng.choice(refs)
        r = rng.random()
        k = rng.randint(0, 4)
        if r < 0.3:
            return f"{a} = {k}"
        if r < 0.45:
            return f"{a} = {b}"
        if r < 0.55:
            return f"{a} is null"
        if r < 0.7:
            return f"{a} is not null"
        if r < 0.8:
            return f"{a} > {k}"
        if r < 0.87:
            return f"{a} in ({k})"
        if r < 0.93:
            return f"({a} = {k} or {b} = {k})"
        return f"{a} is not distinct from {b}"

    # ---- select
    def select(self, depth: int, width: int | None = None, names: list[str] | None = None) -> tuple[str, list[str]]:
        rng = self.rng
        from_sql, alias, cols = self.source(depth)
        refs = [f"{alias}.{c}" for c in cols]
        sql_from = f"from {from_sql}"
        single = True
        commas = False
        for _ in range(rng.choice([0, 0, 1, 1, 2, 3])):
            single = False
            if rng.random() < 0.05:
                # a table function in FROM repeats each row
                ualias, ucol = self.fresh("s"), self.fresh("x")
                arr = rng.choice(["[1, 2, 2]", "[1]", f"[{rng.choice(refs)}, {rng.choice(refs)}]"])
                sql_from += f" cross join unnest({arr}) as {ualias}({ucol})"
                refs.append(f"{ualias}.{ucol}")
                continue
            jsql, jalias, jcols = self.source(depth)
            jrefs = [f"{jalias}.{c}" for c in jcols]
            kind = rng.choice(["join", "join", "left join", "left join", "right join", "full join", "cross join", ","])
            if kind in ("cross join", ","):
                commas = commas or kind == ","
                sql_from += f" {kind} {jsql}" if kind != "," else f", {jsql}"
                refs += jrefs
                continue
            if rng.random() < 0.07:
                # the right side is itself a parenthesised join
                nsql, nalias, ncols = self.source(depth)
                nrefs = [f"{nalias}.{c}" for c in ncols]
                nkind = rng.choice(["join", "left join", "full join"])
                jsql = f"({jsql} {nkind} {nsql} on {rng.choice(jrefs)} = {rng.choice(nrefs)})"
                jrefs += nrefs
            conds = []
            for _ in range(rng.choice([1, 1, 1, 2])):
                op = "=" if rng.random() < 0.9 else "is not distinct from"
                conds.append(f"{rng.choice(refs)} {op} {rng.choice(jrefs)}")
            if rng.random() < 0.2:
                conds.append(f"{rng.choice(jrefs)} = {rng.randint(0, 3)}")
            if rng.random() < 0.1:
                conds.append(f"{rng.choice(refs)} = {rng.randint(0, 3)}")
            if rng.random() < 0.08:
                conds.append(f"{rng.choice(refs)} > {rng.choice(jrefs)}")
            sql_from += f" {kind} {jsql} on " + " and ".join(conds)
            refs += jrefs
        if not single and not commas and rng.random() < 0.08:
            sql_from = f"from ({sql_from[5:]})"
        where = ""
        if rng.random() < 0.45:
            where = " where " + " and ".join(self.predicate(refs) for _ in range(rng.choice([1, 1, 2])))

        mode = rng.choice(["plain", "plain", "plain", "group", "group", "distinct", "window", "star", "global"])
        if width is not None and mode in ("star", "window"):
            mode = "plain"
        if mode == "star" and not single:
            mode = "plain"

        def outs(n: int) -> list[str]:
            if names is not None:
                return names[:n] + [self.fresh("c") for _ in range(max(0, n - len(names)))]
            return [self.fresh("c") for _ in range(n)]

        if mode == "star":
            sql = f"select * {sql_from}{where}"
            return self._tail(sql), list(cols)
        if mode == "global":
            n = width or rng.randint(1, 2)
            aggs = [rng.choice(["count(*)", f"sum({rng.choice(refs)})", f"max({rng.choice(refs)})"]) for _ in range(n)]
            o = outs(n)
            return f"select {', '.join(f'{a} as {x}' for a, x in zip(aggs, o, strict=True))} {sql_from}{where}", o
        if mode == "group":
            gn = rng.randint(1, 3)
            gexprs = [self.expr(refs) if rng.random() < 0.3 else rng.choice(refs) for _ in range(gn)]
            shown = [g for g in gexprs if rng.random() < 0.85]
            an = rng.randint(0, 2)
            aggs = [
                rng.choice(
                    ["count(*)", f"sum({rng.choice(refs)})", f"max({rng.choice(refs)})", f"min({rng.choice(refs)})"]
                )
                for _ in range(an)
            ]
            items = shown + aggs
            if width is not None:
                while len(items) < width:
                    items.append("count(*)")
                items = items[:width]
            if not items:
                items = ["count(*)"]
            o = outs(len(items))
            having = f" having count(*) > {rng.randint(0, 2)}" if rng.random() < 0.15 else ""
            style = rng.random()
            if style < 0.15 and shown == gexprs and items[: len(shown)] == shown:
                gby = ", ".join(str(i + 1) for i in range(len(shown)))
            elif any(" is " in g for g in gexprs):
                gby = ", ".join(gexprs)  # sqlglot cannot parse IS [NOT] NULL inside ROLLUP (...)
            elif style < 0.25:
                gby = rng.choice(["rollup", "cube"]) + " (" + ", ".join(gexprs) + ")"
            elif style < 0.3:
                gby = "grouping sets (" + ", ".join(f"({g})" for g in gexprs) + rng.choice(["", ", ()"]) + ")"
            else:
                gby = ", ".join(gexprs)
            sql = f"select {', '.join(f'{e} as {x}' for e, x in zip(items, o, strict=True))} {sql_from}{where} group by {gby}{having}"
            return self._tail(sql), o
        if mode == "window":
            pn = rng.randint(0, 2)
            parts = rng.sample(refs, min(pn, len(refs)))
            order = rng.choice(refs)
            fn = rng.choice(["row_number()", "row_number()", "row_number()", "rank()", "count(*)"])
            over = f"({'partition by ' + ', '.join(parts) + ' ' if parts else ''}{'order by ' + order if fn != 'count(*)' else ''})"
            n = rng.randint(1, 4)
            items = [rng.choice(refs) if rng.random() < 0.75 else self.expr(refs) for _ in range(n)]
            items += [p for p in parts if rng.random() < 0.7]
            o = outs(len(items))
            proj = ", ".join(f"{e} as {x}" for e, x in zip(items, o, strict=True))
            cmp = rng.choice(["= 1", "= 1", "= 1", "<= 1", "< 2", "= 2"])
            if rng.random() < 0.5:
                glue = " and " if where else " where "
                del glue
                sql = f"select {proj} {sql_from}{where} qualify {fn} over {over} {cmp}"
                return sql, o
            a = self.fresh("w")
            keep = [x for x in o if rng.random() < 0.9] or o[:1]
            if rng.random() < 0.3:
                # a boolean "is the first row of its partition" flag, filtered (or not) by the outer query
                flag = rng.choice(
                    [f"{fn} over {over} {cmp}", f"case when {fn} over {over} {cmp} then true else false end"]
                )
                inner = f"select {proj}, {flag} as flag {sql_from}{where}"
                test = rng.choice(
                    ["flag", "flag", "flag = true", "flag is true", "not flag", "flag = false", "flag or flag is null"]
                )
                return f"select {', '.join(keep)} from ({inner}) as {a} where {test}", keep
            inner = f"select {proj}, {fn} over {over} as rn {sql_from}{where}"
            return f"select {', '.join(keep)} from ({inner}) as {a} where rn {cmp}", keep
        # plain / distinct
        n = width or rng.randint(1, 5)
        items = [rng.choice(refs) if rng.random() < 0.7 else self.expr(refs) for _ in range(n)]
        if rng.random() < 0.12:
            # an aggregate over a window does not collapse the rows
            part = f"partition by {rng.choice(refs)}" if rng.random() < 0.6 else ""
            fn = rng.choice(["count(*)", f"sum({rng.choice(refs)})", f"max({rng.choice(refs)})", "row_number()"])
            if fn == "row_number()":
                part = (part + " " if part else "") + f"order by {rng.choice(refs)}"
            items[rng.randrange(n)] = f"{fn} over ({part})"
        if rng.random() < 0.06:
            # a set-returning function in the SELECT list repeats the row
            items[rng.randrange(n)] = rng.choice(
                ["unnest([1, 2, 2])", f"unnest([{rng.choice(refs)}, {rng.choice(refs)}])"]
            )
        o = outs(n)
        proj = ", ".join(f"{e} as {x}" for e, x in zip(items, o, strict=True))
        if mode == "plain" and rng.random() < 0.05:
            return f"{sql_from} select {proj}{where}", o  # DuckDB's FROM-first form
        sql = f"select {'distinct ' if mode == 'distinct' else ''}{proj} {sql_from}{where}"
        return self._tail(sql), o

    def _tail(self, sql: str) -> str:
        if self.rng.random() < 0.03:
            return sql + " limit 1"
        return sql
