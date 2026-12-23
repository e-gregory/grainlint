"""Rule INTENT: a fan-out join judged against the grain declared for the result.

``matches``: the rows the join produces are one per declared key and reach the result unmerged;
the fan-out is intended and reported as information.  ``breaks``: the declared key identifies
one row of the side the join repeats, and is not a key of the joined rows; still a warning.
Everything else is left as it was.  ``src/grainlint/intent.py`` states the rule.
"""

from __future__ import annotations

import time

import pytest

from grainlint import Analyzer, Catalog
from grainlint.diagnostics import diagnostics
from grainlint.intent import Declared, judge_fanouts, parse_grain
from tests.conftest import SHOP

CAT = Catalog.from_dict(SHOP)
LINES = "select o.order_id, i.line_no, i.qty from orders o join order_items i on i.order_id = o.order_id"


def judged(sql: str, *grains: str):
    a = Analyzer(CAT).analyze(sql)
    judge_fanouts(a, [d for d in (parse_grain(g, "--grain") for g in grains) if d is not None])
    return a


def verdicts(sql: str, *grains: str) -> list[tuple[str, str, str | None]]:
    return [(j.right, j.severity, j.intent) for j in judged(sql, *grains).joins]


# ------------------------------------------------- a fan-out that produces the declared grain
MATCHES = [
    # the textbook case: orders to their lines, declared one row per line
    (LINES, "order_id, line_no"),
    # a wider declared key still holds for those rows
    (LINES, "order_id, line_no, qty"),
    # the join is in a CTE whose rows reach the result untouched
    (
        f"with joined as ({LINES}), final as (select * from joined where qty > 0) select * from final",
        "order_id, line_no",
    ),
    # ... or in a subquery in FROM
    (f"select s.order_id, s.line_no from ({LINES}) s", "order_id, line_no"),
    # a cross join declared as the product it is
    ("select c.customer_id, p.product_id from customers c cross join products p", "customer_id, product_id"),
    # a GROUP BY that merges nothing: the joined rows are already one per declared key
    (
        (
            "select o.order_id, i.line_no, sum(o.amount) as amount from orders o "
            "join order_items i on i.order_id = o.order_id group by o.order_id, i.line_no"
        ),
        "order_id, line_no",
    ),
    # every branch of a UNION ALL, when a column tells the branches apart
    (
        (
            f"select 'a' as src, x.* from ({LINES}) x union all "
            "select 'b' as src, o.order_id, i.line_no, i.qty from orders o join order_items i on i.order_id = o.order_id"
        ),
        "src, order_id, line_no",
    ),
    # LIMIT and QUALIFY drop rows; the ones left are still the joined rows, one per declared key
    (f"{LINES} limit 10", "order_id, line_no"),
    # a key that is an expression over the joined rows
    (
        (
            "select o.order_id || '-' || i.line_no as line_key, i.qty from orders o "
            "join order_items i on i.order_id = o.order_id where i.line_no is not null"
        ),
        "line_key",
    ),
]


@pytest.mark.parametrize("sql, grain", MATCHES)
def test_a_fanout_that_produces_the_declared_grain_is_intended(sql, grain):
    a = judged(sql, grain)
    fan = [j for j in a.joins if j.cardinality in ("one_to_many", "many_to_many", "cross")]
    assert fan
    for j in fan:
        assert (j.severity, j.intent, j.declared, j.fans_out) == ("info", "matches", "--grain", False)
        assert "intended: the result is one row per" in j.message
        assert "the declared grain (--grain)" in j.message
    ds = [d for d in diagnostics(a) if d.code == "GL02"]
    assert {(d.severity, d.intent) for d in ds} == {("info", "matches")}


def test_without_a_declared_grain_nothing_changes():
    assert verdicts(LINES) == [("i", "warning", None)]
    a = judged(LINES)
    assert "intended" not in a.joins[0].message


def test_any_one_of_several_declared_keys_can_match():
    assert verdicts(LINES, "customer_id", "order_id, line_no") == [("i", "info", "matches")]


# ---------------------------------------------------- a declared grain the join breaks
def test_a_fanout_that_repeats_the_rows_the_declared_key_identifies_breaks_it():
    a = judged("select o.order_id, i.qty from orders o join order_items i on i.order_id = o.order_id", "order_id")
    (j,) = a.joins
    assert (j.severity, j.intent, j.declared, j.fans_out) == ("warning", "breaks", "--grain", True)
    assert j.message.endswith(
        "this breaks the declared grain (--grain): (order_id) identifies one row of o, and this join can repeat that row"
    )
    (d,) = [d for d in diagnostics(a) if d.code == "GL02"]
    assert (d.severity, d.intent) == ("warning", "breaks")


def test_the_declared_key_can_be_read_from_the_other_side_of_the_equality():
    # i.order_id = o.order_id: the declared column is the lines' copy of the order key
    sql = "select i.order_id, i.qty from orders o join order_items i on i.order_id = o.order_id"
    assert verdicts(sql, "order_id") == [("i", "warning", "breaks")]


def test_only_the_join_that_breaks_the_grain_is_blamed():
    # the first join produces the declared rows; the second repeats them once per payment
    sql = (
        "select o.order_id, i.line_no, p.method from orders o join order_items i on i.order_id = o.order_id "
        "join payments p on p.order_id = o.order_id"
    )
    assert verdicts(sql, "order_id, line_no") == [("i", "warning", None), ("p", "warning", "breaks")]


def test_a_cross_join_breaks_a_key_of_one_side():
    sql = "select c.customer_id, c.name from customers c cross join products p"
    assert verdicts(sql, "customer_id") == [("p", "warning", "breaks")]


# ------------------------------------------------- neither: left as it was
NEITHER = [
    # the declared key is not proven and not broken by the join: it has a column of the many side
    # that the side's key does not determine as far as anyone declared
    (LINES.replace("i.line_no", "i.product_id"), "order_id, product_id"),
    # the declared key is coarser than the side the join repeats: it was not a key before the join either
    ("select o.customer_id, i.qty from orders o join order_items i on i.order_id = o.order_id", "customer_id"),
    # a declared column that is not in the result says nothing
    (LINES, "order_id, sku"),
]


@pytest.mark.parametrize("sql, grain", NEITHER)
def test_a_declared_key_that_is_neither_proven_nor_broken_by_the_join_intends_nothing(sql, grain):
    a = judged(sql, grain)
    assert [(j.severity, j.intent) for j in a.joins] == [("warning", None)]
    assert "declared grain" not in a.joins[0].message


REAGGREGATED = [
    # the CTE's rows are summed afterwards: the GROUP BY proves the declared grain, the fan-out does not produce it
    (
        (
            "with joined as (select o.order_id, o.amount, i.qty from orders o join order_items i on i.order_id = o.order_id) "
            "select order_id, sum(amount) as amount from joined group by order_id"
        ),
        "order_id",
    ),
    # ... also when the CTE itself is one row per some other declared-looking key
    (f"with joined as ({LINES}) select order_id, count(*) as n from joined group by order_id", "order_id"),
    # deduplicated afterwards: the fan-out is real, something else picks one row
    (
        (
            "select o.order_id, i.qty from orders o join order_items i on i.order_id = o.order_id "
            "qualify row_number() over (partition by o.order_id order by i.line_no) = 1"
        ),
        "order_id",
    ),
    (
        (
            "with joined as (select o.order_id, i.qty, row_number() over (partition by o.order_id order by i.line_no) as rn "
            "from orders o join order_items i on i.order_id = o.order_id) select order_id, qty from joined where rn = 1"
        ),
        "order_id",
    ),
    ("select distinct o.order_id from orders o join order_items i on i.order_id = o.order_id", "order_id"),
    # a subquery that is only tested for membership never hands its rows on
    (
        (
            "select c.customer_id from customers c where c.customer_id in "
            "(select o.customer_id from orders o join order_items i on i.order_id = o.order_id)"
        ),
        "customer_id",
    ),
    # LIMIT 1 proves any key; that is not the join producing the declared rows
    ("select o.order_id, i.qty from orders o join order_items i on i.order_id = o.order_id limit 1", "order_id"),
]


@pytest.mark.parametrize("sql, grain", REAGGREGATED)
def test_a_fanout_collapsed_by_a_later_step_is_not_matched_by_the_grain_that_step_produces(sql, grain):
    a = judged(sql, grain)
    assert a.rel.key_status(parse_grain(grain).columns) is not None, "the declared grain does hold for the result"
    fan = [j for j in a.joins if j.cardinality == "one_to_many"]
    assert fan
    assert all(j.intent is None for j in fan)
    assert all(j.severity == "warning" or j.absorbed for j in fan)


def test_a_double_count_stays_a_warning_whatever_is_declared():
    sql = "select o.order_id, sum(o.amount) as total from orders o join order_items i on i.order_id = o.order_id group by 1"
    a = judged(sql, "order_id")
    assert a.rel.key_status(["order_id"]) is not None
    assert [(i.code, i.severity) for i in a.issues] == [("fanout-aggregate", "warning")]
    assert [(j.severity, j.intent) for j in a.joins] == [("warning", None)]
    assert [(d.code, d.severity) for d in diagnostics(a) if d.code in ("GL02", "GL05")] == [
        ("GL05", "warning"),
        ("GL02", "warning"),
    ]


def test_an_absorbed_fanout_and_other_joins_are_left_alone():
    sql = "select o.order_id, sum(i.qty) as qty from orders o join order_items i on i.order_id = o.order_id group by 1"
    (j,) = judged(sql, "order_id").joins
    assert (j.severity, j.absorbed, j.intent) == ("info", True, None)
    # an unknown-granularity join is not a fan-out: nothing is known to judge
    sql = "select o.order_id, m.x from orders o join mystery m on m.k = o.order_id"
    (j,) = judged(sql, "order_id").joins
    assert (j.cardinality, j.severity, j.intent) == ("unknown", "warning", None)
    # a many-to-one join was never a finding
    sql = "select o.order_id, c.name from orders o join customers c on c.customer_id = o.customer_id"
    (j,) = judged(sql, "order_id").joins
    assert (j.cardinality, j.intent) == ("many_to_one", None)


def test_known_limit_a_matched_cte_that_is_also_aggregated_elsewhere():
    # The joined rows are the result's rows, so the fan-out is intended.  The same CTE is also summed
    # per customer, which counts each order once per line: grainlint does not follow a fan-out across
    # CTEs to an aggregate (GL05 looks at one SELECT), with or without a declared grain
    sql = (
        "with lines as (select o.order_id, o.customer_id, o.amount, i.line_no from orders o "
        "join order_items i on i.order_id = o.order_id), "
        "per_customer as (select customer_id, sum(amount) as spent from lines group by customer_id) "
        "select l.order_id, l.line_no, t.spent from lines l join per_customer t on t.customer_id = l.customer_id"
    )
    assert verdicts(sql, "order_id, line_no")[0] == ("i", "info", "matches")


# -------------------------------------------------------------- which SELECTs
def test_which_selects_hand_their_rows_on():
    sql = (
        "with a as (select * from orders), b as (select customer_id, count(*) as n from a group by 1), "
        "c as (select * from a where amount > 0) "
        "select c.order_id, b.n from c join b on b.customer_id = c.customer_id"
    )
    a = Analyzer(CAT).analyze(sql)
    flags = {s.name: (s.reaches_output, s.collapses) for s in a.selects}
    # a is read by c (kept) and by b (grouped); b's rows reach the result, the rows b grouped do not through b
    assert flags == {"a": (True, False), "b": (True, True), "c": (True, False), "query": (True, False)}
    a = Analyzer(CAT).analyze("with a as (select * from orders) select customer_id, count(*) from a group by 1")
    assert {s.name: s.reaches_output for s in a.selects} == {"a": False, "query": True}
    a = Analyzer(CAT).analyze("with a as (select * from orders) select order_id from a union select order_id from a")
    assert {s.name: s.reaches_output for s in a.selects} == {"a": False, "query": True}
    a = Analyzer(CAT).analyze(
        "with a as (select * from orders) select order_id from a union all select order_id from a"
    )
    assert {s.name: s.reaches_output for s in a.selects} == {"a": True, "query": True}


# ----------------------------------------------------------------- plumbing
@pytest.mark.parametrize(
    "spec, cols",
    [
        ("order_id, line_no", ("order_id", "line_no")),
        ("(Order_ID,line_no)", ("order_id", "line_no")),
        (["order_id", "LINE_NO"], ("order_id", "line_no")),
        ('"order_id"', ("order_id",)),
        ("a, a", ("a",)),
    ],
)
def test_parse_grain(spec, cols):
    assert parse_grain(spec, "x") == Declared(cols, "x")


@pytest.mark.parametrize("spec", ["", "  ", "()", []])
def test_parse_grain_of_nothing(spec):
    assert parse_grain(spec) is None


def test_judging_is_a_no_op_on_a_query_that_did_not_parse():
    a = Analyzer(CAT).analyze("select from where")
    assert judge_fanouts(a, [Declared(("a",))]) == 0


def test_breaking_one_declared_grain_is_not_excused_by_matching_another():
    # two declarations that disagree: one row per order, and one row per line
    assert verdicts(LINES, "order_id, line_no", "order_id") == [("i", "warning", "breaks")]
    assert verdicts(LINES, "order_id", "order_id, line_no") == [("i", "warning", "breaks")]
    a = judged(LINES, "order_id, line_no", "order_id")
    assert "this breaks the declared grain (--grain): (order_id)" in a.joins[0].message


# ----------------------------------------- the declared key says nothing about the join
UNIQUE = Catalog.from_dict(
    {
        "orders": {"columns": ["order_id", "customer_id", "amount"], "keys": [["order_id"]]},
        "items": {
            "columns": ["order_id", "line_no", "line_uid", "qty"],
            "keys": [["order_id", "line_no"], ["line_uid"]],
        },
        "payments": {"columns": ["payment_id", "order_id"], "keys": [["payment_id"]]},
        "refunds": {"columns": ["refund_id", "order_id", "line_no"], "keys": [["refund_id"]]},
    }
)
JOINED = "orders o join items i on i.order_id = o.order_id"


def intents(sql: str, grain: str) -> list[tuple[str, str, str | None]]:
    a = Analyzer(UNIQUE, "duckdb").analyze(sql)
    assert a.error is None
    declared = parse_grain(grain, "--grain")
    assert declared is not None
    judge_fanouts(a, [declared])
    return [(j.right, j.severity, j.intent) for j in a.joins]


@pytest.mark.parametrize(
    "sql, grain",
    [
        # a number given to the joined rows is unique whatever the join did
        (f"select row_number() over (order by o.order_id) as sk, o.order_id, o.amount from {JOINED}", "sk"),
        (
            f"with j as (select row_number() over (order by o.order_id) as sk, o.amount from {JOINED}) select * from j",
            "sk",
        ),
        (f"select 'x' || cast(row_number() over (order by o.order_id) as varchar) as sk, o.amount from {JOINED}", "sk"),
        (f"select row_number() over (order by o.order_id) as sk, o.amount from {JOINED} qualify sk < 100", "sk"),
        (
            f"select o.order_id, row_number() over (partition by o.order_id order by i.qty) as n from {JOINED}",
            "order_id, n",
        ),
        # an outer join leaves the key NULL on every unmatched row
        ("select o.order_id, p.payment_id from orders o left join payments p on p.order_id = o.order_id", "payment_id"),
        (
            "select o.order_id, p.payment_id from payments p right join orders o on p.order_id = o.order_id",
            "payment_id",
        ),
        (
            (
                "with j as (select p.payment_id as x from orders o left join payments p on p.order_id = o.order_id) "
                "select x as payment_id from j"
            ),
            "payment_id",
        ),
        (
            (
                f"select o.order_id, o.amount, r.refund_id from {JOINED} "
                "left join refunds r on r.order_id = i.order_id and r.line_no = i.line_no"
            ),
            "refund_id",
        ),
        # a window adds the order's amount up once per line, here or in a later SELECT
        (
            f"select o.order_id, i.line_no, sum(o.amount) over (partition by o.customer_id) as spent from {JOINED}",
            "order_id, line_no",
        ),
        (
            (
                f"with j as (select o.order_id, i.line_no, o.customer_id as c, o.amount * 2 as x from {JOINED}) "
                "select order_id, line_no, sum(x) over (partition by c) as spent from j"
            ),
            "order_id, line_no",
        ),
        # the CTE has a column of the declared name, but the result's is another
        (
            (
                "with j as (select o.order_id, p.payment_id as id, "
                "row_number() over (partition by o.order_id order by p.payment_id) as rn "
                "from orders o join payments p on p.order_id = o.order_id) select order_id as id from j where rn = 1"
            ),
            "id",
        ),
    ],
)
def test_a_declared_key_that_holds_whatever_was_joined_intends_nothing(sql, grain):
    got = intents(sql, grain)
    assert got
    assert all((severity, intent) == ("warning", None) for _, severity, intent in got)


@pytest.mark.parametrize(
    "sql, grain",
    [
        # renamed on the way
        (
            f"with j as (select o.order_id as a, i.line_no as b from {JOINED}) select a as order_id, b as line_no from j",
            "order_id, line_no",
        ),
        # the declared `id` is the CTE's line_uid, not the CTE's own `id`
        (
            f"with j as (select o.order_id as id, i.line_uid from {JOINED}) select line_uid as id, id as order_id from j",
            "id",
        ),
        # branches of a UNION ALL line up by position
        (
            (
                f"select 1 as src, o.order_id as a, i.line_no as b from {JOINED} union all "
                f"select 2, o.order_id, i.line_no from {JOINED}"
            ),
            "src, a, b",
        ),
        # the key is read from the other side of a join on it
        (
            (
                f"with j as (select o.order_id, i.line_no from {JOINED}) "
                "select o2.order_id, j.line_no from orders o2 join j on j.order_id = o2.order_id"
            ),
            "order_id, line_no",
        ),
        # the unmatched rows are filtered out
        (
            (
                "select o.order_id, p.payment_id from orders o left join payments p on p.order_id = o.order_id "
                "where p.payment_id is not null"
            ),
            "payment_id",
        ),
        # a window over the values of the lines themselves counts each once
        (
            f"select o.order_id, i.line_no, sum(i.qty) over (partition by o.order_id) as q from {JOINED}",
            "order_id, line_no",
        ),
    ],
)
def test_the_declared_key_is_followed_to_the_join_by_lineage(sql, grain):
    got = intents(sql, grain)
    assert got
    assert all((severity, intent) == ("info", "matches") for _, severity, intent in got)


def test_a_broken_grain_is_found_through_a_rename():
    sql = f"with j as (select o.order_id as a, i.qty from {JOINED}) select a as order_id, qty from j"
    assert intents(sql, "order_id") == [("i", "warning", "breaks")]


SHARE = (
    f"select i.line_uid, i.qty * o.amount / sum(i.qty * o.amount) over (partition by o.order_id) as share from {JOINED}"
)


def test_a_window_over_a_value_of_the_line_is_not_a_double_count():
    # the share of revenue: the quantity makes the product a value of the line, whatever the price is repeated for
    assert intents(SHARE, "line_uid") == [("i", "info", "matches")]


@pytest.mark.parametrize(
    "sql, grain",
    [
        # a CTE with a column list calls its columns something else
        (
            (
                f"with j(sk, amt) as (select row_number() over (order by o.order_id) as rn, o.amount from {JOINED}) "
                "select * from j"
            ),
            "sk",
        ),
        (
            (
                "with j(oid, pid) as (select o.order_id, p.payment_id from orders o "
                "left join payments p on p.order_id = o.order_id) select * from j"
            ),
            "pid",
        ),
        (
            (
                f"with j(a, b, c, x) as (select o.order_id, i.line_no, o.customer_id, o.amount from {JOINED}) "
                "select a, b, sum(x) over (partition by c) as t from j"
            ),
            "a, b",
        ),
        # an aggregate with a FILTER
        (
            (
                "select o.order_id, i.line_no, sum(o.amount) filter (where i.qty > 0) over (partition by o.customer_id) as t "
                f"from {JOINED}"
            ),
            "order_id, line_no",
        ),
        # a DISTINCT that merges nothing stands between the join and the sum, or the key
        (
            (
                f"with j as (select distinct o.order_id, i.line_no, o.customer_id as c, o.amount as x from {JOINED}) "
                "select order_id, line_no, sum(x) over (partition by c) as t from j"
            ),
            "order_id, line_no",
        ),
        (f"select * replace (row_number() over () as amount) from {JOINED}", "amount"),
    ],
)
def test_what_repeats_or_makes_up_a_value_is_seen_through_the_syntax_around_it(sql, grain):
    got = intents(sql, grain)
    assert got
    assert all(severity == "warning" for _, severity, _ in got)


def test_a_named_window_is_resolved():
    sql = f"select o.order_id, i.line_no, sum(o.amount) over w as t from {JOINED} window w as (partition by i.line_uid)"
    assert intents(sql, "order_id, line_no") == [("i", "info", "matches")]


def test_a_column_list_does_not_hide_a_legitimate_grain():
    sql = f"with j(line_no, order_id) as (select o.order_id, i.line_no from {JOINED}) select * from j"
    assert intents(sql, "order_id, line_no") == [("i", "info", "matches")]


def test_ctes_that_read_each_other_many_times_are_followed_no_further_than_is_worth_it():
    cols = [f"c{i}" for i in range(24)]
    ctes = [f"j0 as (select o.order_id, i.line_no, {', '.join(f'o.amount as {c}' for c in cols)} from {JOINED})"]
    for n in range(1, 25):
        mixed = ", ".join(f"a.{c} + b.{cols[(k * 7 + n) % 24]} as {c}" for k, c in enumerate(cols))
        on = "a.order_id = b.order_id and a.line_no = b.line_no"
        ctes.append(f"j{n} as (select a.order_id, a.line_no, {mixed} from j{n - 1} a join j{n - 1} b on {on})")
    sql = f"with {', '.join(ctes)} select order_id, line_no, sum(c0 + c1) over () as t from j24"
    a = Analyzer(UNIQUE, "duckdb").analyze(sql)
    declared = parse_grain("order_id, line_no")
    assert declared is not None
    start = time.monotonic()
    judge_fanouts(a, [declared])
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    "value, intended",
    [
        ("o.amount + i.qty", False),
        ("-(o.amount - coalesce(i.qty, 0))", False),
        ("case when i.line_no > 0 then o.amount end", False),
        ("case when o.customer_id = 1 then i.qty else 0 end", True),
        ("i.qty * (o.amount + 1)", True),
        # a count written with constants counts what its condition reads
        ("case when o.customer_id = 1 then 1 else 0 end", False),
        ("case when i.qty > 1 then 1 else 0 end", True),
        ("round((o.amount + i.qty) / 2, 2)", False),
        ("coalesce(i.qty * o.amount, 0) * 1.0", True),
    ],
)
def test_each_term_of_a_window_sum_counts(value, intended):
    got = intents(f"select i.line_uid, sum({value}) over () as t from {JOINED}", "line_uid")
    assert got == [("i", "info", "matches") if intended else ("i", "warning", None)]


def test_an_average_of_differences_is_one_of_the_lines():
    sql = f"select i.line_uid, avg(i.qty - o.amount) over () as t from {JOINED}"
    assert intents(sql, "line_uid") == [("i", "info", "matches")]
    sql = f"select i.line_uid, avg(case when i.qty > 1 then o.amount end) over () as t from {JOINED}"
    assert intents(sql, "line_uid") == [("i", "warning", None)]


@pytest.mark.parametrize(
    "columns, tail",
    [
        ("", "qualify row_number() over (partition by i.line_uid order by i.qty) = 1"),
        ("", "qualify count(*) over (partition by o.order_id) > 1"),
        ("distinct on (i.line_uid)", ""),
        ("", "limit 1000"),
        ("distinct", ""),
    ],
)
def test_a_step_that_drops_other_rows_does_not_make_the_sum_right(columns, tail):
    sql = (
        f"with j as (select {columns} o.order_id, i.line_uid, i.qty, o.amount as x from {JOINED} {tail}) "
        "select order_id, line_uid, sum(x) over () as t from j"
    )
    assert intents(sql, "line_uid") == [("i", "warning", None)]


def test_a_sum_after_a_step_that_drops_the_copies_of_another_join():
    sql = (
        f"with a as (select o.order_id, o.amount, i.line_uid from {JOINED}), "
        "b as (select a.line_uid, a.amount, t.line_uid as tag from a join items t on t.order_id = a.order_id "
        "qualify row_number() over (partition by a.line_uid order by t.line_no) = 1) "
        "select a.line_uid, sum(b.amount) over () as t from a join b on b.line_uid = a.line_uid"
    )
    assert intents(sql, "line_uid")[0][1:] == ("warning", None)
