"""Rule classes.  Imported lazily from the plugin's ``get_rules`` hook."""

from __future__ import annotations

import bisect
import os
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from sqlfluff.core.rules import BaseRule, LintResult, RuleContext
from sqlfluff.core.rules.crawlers import RootOnlyCrawler

from grainlint.analyzer import Analysis, Analyzer, Options
from grainlint.diagnostics import Diagnostic, diagnostics
from grainlint.relation import Catalog

if TYPE_CHECKING:
    # the mixin is checked as the BaseRule it is combined with; at run time it must not be one
    _MixinBase = BaseRule
else:
    _MixinBase = object

#: SQLFluff dialect name -> sqlglot dialect name
DIALECTS = {
    "ansi": None, "snowflake": "snowflake", "bigquery": "bigquery", "postgres": "postgres", "redshift": "redshift",
    "duckdb": "duckdb", "databricks": "databricks", "sparksql": "spark", "hive": "hive", "tsql": "tsql", "mysql": "mysql",
    "mariadb": "mysql", "trino": "trino", "athena": "athena", "clickhouse": "clickhouse", "oracle": "oracle",
    "sqlite": "sqlite", "teradata": "teradata", "exasol": "exasol", "starrocks": "starrocks", "doris": "doris",
    "materialize": "materialize", "greenplum": "postgres", "vertica": "postgres", "impala": "hive", "db2": None,
    "soql": None, "flink": None,
}  # fmt: skip


def _none(v: Any) -> Any:
    return None if v in (None, "", "None", "none") else v


@lru_cache(maxsize=8)
def _catalog(
    catalog: str | None, manifest: str | None, strict: bool, _stamp: tuple[float | None, ...]
) -> tuple[Catalog, str | None]:
    if catalog:
        import json

        from grainlint.cli import load_catalog

        dialect = None
        if catalog.endswith(".json"):
            with open(catalog, encoding="utf-8") as fh:
                dialect = (json.load(fh) or {}).get("dialect")
        return load_catalog(catalog), dialect
    if manifest:
        from grainlint.dbt import analyze_manifest, load_manifest

        pa = analyze_manifest(load_manifest(manifest), options=Options.strict() if strict else None)
        return pa.catalog(), pa.manifest.dialect
    return Catalog(), None


def _stamp(*paths: str | None) -> tuple[float | None, ...]:
    out: list[float | None] = []
    for p in paths:
        try:
            out.append(os.path.getmtime(p) if p else None)
        except OSError:
            out.append(None)
    return tuple(out)


@lru_cache(maxsize=64)
def _analyse(
    sql: str,
    dialect: str | None,
    catalog: str | None,
    manifest: str | None,
    strict: bool,
    stamp: tuple[float | None, ...],
) -> Analysis:
    cat, _ = _catalog(catalog, manifest, strict, stamp)
    return Analyzer(cat, dialect, Options.strict() if strict else Options()).analyze(sql)


class _GrainRule(_MixinBase):
    """Mixin: analyse the whole file once (cached across the GL rules) and report selected diagnostics.

    Not a ``BaseRule`` subclass itself, because SQLFluff's rule metaclass requires every rule class
    to be named ``Rule_<code>``.
    """

    groups: tuple[str, ...] = ("all", "grainlint")
    crawl_behaviour = RootOnlyCrawler()
    config_keywords = ["grainlint_catalog", "grainlint_manifest", "grainlint_strict", "grainlint_dialect"]
    is_fix_compatible = False
    codes: tuple[str, ...] = ()
    # set by SQLFluff from the [sqlfluff:rules:...] config, one attribute per config keyword
    grainlint_catalog: str | None
    grainlint_manifest: str | None
    grainlint_strict: str | bool
    grainlint_dialect: str | None

    def _wanted(self, d: Diagnostic) -> bool:
        return d.code in self.codes

    def _eval(self, context: RuleContext) -> list[LintResult] | None:
        root = context.segment
        sql = root.raw
        if not sql.strip():
            return None
        catalog = _none(self.grainlint_catalog)
        manifest = _none(self.grainlint_manifest)
        strict = str(self.grainlint_strict).lower() == "true"
        dialect = _none(self.grainlint_dialect) or DIALECTS.get(context.dialect.name)
        if dialect is None and (catalog or manifest):
            dialect = _catalog(catalog, manifest, strict, _stamp(catalog, manifest))[1]
        try:
            a = _analyse(sql, dialect, catalog, manifest, strict, _stamp(catalog, manifest))
        except Exception as e:  # noqa: BLE001  # pragma: no cover - never break a lint run
            self.logger.warning("grainlint could not analyse the file: %s", e)
            return None
        if a.error:
            return None  # SQLFluff reports its own parse errors
        raws = list(root.raw_segments)
        starts = [seg.pos_marker.templated_slice.start for seg in raws]
        out: list[LintResult] = []
        for d in diagnostics(a, subqueries=self._subqueries()):
            if not self._wanted(d) or d.start is None:
                continue
            i = max(0, bisect.bisect_right(starts, d.start) - 1)
            out.append(LintResult(anchor=raws[i], description=self._describe(d)))
        return out or None

    def _subqueries(self) -> bool:
        return False

    def _describe(self, d: Diagnostic) -> str:
        return d.message[0].upper() + d.message[1:]


class Rule_GL01(_GrainRule, BaseRule):
    """Grain: the unique key of each query, inferred by static analysis.

    Not a problem to fix: this rule annotates every CTE and the final
    ``SELECT`` with its grain, for example ``Grain: (customer_id)  [GROUP BY]``.
    Several candidate keys are separated by ``|``; a trailing ``?`` marks a key
    that is unique only among rows where it is not NULL.

    **Anti-pattern**

    A query whose grain cannot be inferred (reported as ``unknown``):

    .. code-block:: sql

        SELECT o.customer_id, p.amount
        FROM orders AS o
        INNER JOIN payments AS p ON o.order_id = p.order_id

    **Best practice**

    Make the grain explicit: aggregate, deduplicate, or select a key.

    .. code-block:: sql

        SELECT o.customer_id, SUM(p.amount) AS paid
        FROM orders AS o
        INNER JOIN payments AS p ON o.order_id = p.order_id
        GROUP BY o.customer_id
    """

    name = "grainlint.grain"
    groups = ("all", "grainlint", "grainlint.info")
    codes = ("GL01",)
    config_keywords = [*_GrainRule.config_keywords, "report_unknown_grain", "report_subqueries"]
    report_unknown_grain: str | bool
    report_subqueries: str | bool

    def _wanted(self, d: Diagnostic) -> bool:
        if d.code != "GL01":
            return False
        return str(self.report_unknown_grain).lower() == "true" or ": unknown" not in d.message

    def _subqueries(self) -> bool:
        return str(self.report_subqueries).lower() == "true"


class Rule_GL02(_GrainRule, BaseRule):
    """Fan-out join: the joined relation is not unique on the join key.

    Each row of the left side can match several rows, so the result has more
    rows than the left side and its measures repeat.

    **Anti-pattern**

    ``payments`` has one row per payment, not per order:

    .. code-block:: sql

        SELECT o.order_id, o.amount, p.method
        FROM orders AS o
        LEFT JOIN payments AS p ON o.order_id = p.order_id

    **Best practice**

    Join to something that is unique on the join key, or aggregate first.

    .. code-block:: sql

        WITH paid AS (
            SELECT order_id, SUM(amount) AS paid_amount
            FROM payments
            GROUP BY order_id
        )

        SELECT o.order_id, o.amount, paid.paid_amount
        FROM orders AS o
        LEFT JOIN paid ON o.order_id = paid.order_id
    """

    name = "grainlint.fanout_join"
    groups = ("all", "grainlint", "grainlint.risk")
    codes = ("GL02",)


class Rule_GL03(_GrainRule, BaseRule):
    """Unknown-granularity join: no unique key is known for the joined relation.

    The join may or may not multiply rows; nothing known about the relation
    settles it.

    **Anti-pattern**

    .. code-block:: sql

        SELECT o.order_id, e.type
        FROM orders AS o
        LEFT JOIN events AS e ON o.customer_id = e.user_id

    **Best practice**

    Declare or test a key upstream (a dbt ``unique`` test, a catalog entry),
    or deduplicate explicitly.

    .. code-block:: sql

        SELECT o.order_id, e.type
        FROM orders AS o
        LEFT JOIN (
            SELECT * FROM events
            QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY ts DESC) = 1
        ) AS e ON o.customer_id = e.user_id
    """

    name = "grainlint.unknown_join"
    groups = ("all", "grainlint", "grainlint.risk")
    codes = ("GL03",)


class Rule_GL04(_GrainRule, BaseRule):
    """One-to-one join: both sides are unique on the join key.

    Informational.  One-to-one joins never change the grain; they often mean
    the two relations could be one.

    **Anti-pattern**

    .. code-block:: sql

        SELECT a.customer_id, a.orders, b.payments
        FROM customer_orders AS a
        INNER JOIN customer_payments AS b ON a.customer_id = b.customer_id

    **Best practice**

    Nothing to fix; the rule documents the join's cardinality.

    .. code-block:: sql

        SELECT a.customer_id, a.orders, b.payments
        FROM customer_orders AS a
        INNER JOIN customer_payments AS b ON a.customer_id = b.customer_id
    """

    name = "grainlint.one_to_one_join"
    groups = ("all", "grainlint", "grainlint.info")
    codes = ("GL04",)


class Rule_GL05(_GrainRule, BaseRule):
    """Double counting: SUM / AVG over rows that a fan-out join repeats within a group.

    **Anti-pattern**

    Every order row appears once per order line, so ``o.amount`` is added
    several times:

    .. code-block:: sql

        SELECT o.customer_id, SUM(o.amount) AS revenue
        FROM orders AS o
        INNER JOIN order_items AS i ON o.order_id = i.order_id
        GROUP BY o.customer_id

    **Best practice**

    Aggregate each table at its own grain before joining.

    .. code-block:: sql

        SELECT customer_id, SUM(amount) AS revenue
        FROM orders
        GROUP BY customer_id
    """

    name = "grainlint.double_count"
    groups = ("all", "grainlint", "grainlint.risk")
    codes = ("GL05",)


class Rule_GL06(_GrainRule, BaseRule):
    """Range join: unique only if the joined ranges never overlap.

    Informational.  An equi-join plus a range condition (an as-of or SCD2
    lookup) keeps the left grain only when validity ranges do not overlap,
    which static analysis cannot see.

    **Anti-pattern**

    .. code-block:: sql

        SELECT o.order_id, p.plan
        FROM orders AS o
        LEFT JOIN plan_history AS p
            ON o.customer_id = p.customer_id
            AND o.created_at >= p.valid_from AND o.created_at < p.valid_to

    **Best practice**

    Keep the pattern, and test upstream that ranges do not overlap.

    .. code-block:: sql

        SELECT o.order_id, p.plan
        FROM orders AS o
        LEFT JOIN plan_history AS p
            ON o.customer_id = p.customer_id
            AND o.created_at >= p.valid_from AND o.created_at < p.valid_to
    """

    name = "grainlint.range_join"
    groups = ("all", "grainlint", "grainlint.info")
    codes = ("GL06",)


RULES: list[type[BaseRule]] = [Rule_GL01, Rule_GL02, Rule_GL03, Rule_GL04, Rule_GL05, Rule_GL06]
