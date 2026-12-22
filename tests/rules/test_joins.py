"""Rule JOIN: cardinality classification and key propagation."""

import pytest

# (sql, expected grain, expected join cardinalities in source order)
INNER = [
    # many-to-one: the lookup side is unique on the join key; left grain survives
    (
        "select o.order_id, c.name from orders o join customers c on o.customer_id = c.customer_id",
        "(order_id)",
        ["many_to_one"],
    ),
    (
        "select o.order_id, c.name from orders o join customers c on c.customer_id = o.customer_id",
        "(order_id)",
        ["many_to_one"],
    ),
    # joining on a UNIQUE (lax) column is enough: NULLs never match
    ("select o.order_id from orders o join customers c on o.status = c.email", "(order_id)", ["many_to_one"]),
    # one-to-many: the result takes the grain of the many side
    (
        "select o.order_id, i.line_no from orders o join order_items i on o.order_id = i.order_id",
        "(line_no, order_id)",
        ["one_to_many"],
    ),
    (
        "select o.order_id, p.payment_id from orders o join payments p on p.order_id = o.order_id",
        "(payment_id)",
        ["one_to_many"],
    ),
    ("select o.amount, p.method from orders o join payments p on p.order_id = o.order_id", "unknown", ["one_to_many"]),
    # many-to-many: only the combination of both keys identifies a row
    (
        "select o.order_id, p.payment_id from orders o join payments p on o.customer_id = p.amount",
        "(order_id, payment_id)",
        ["many_to_many"],
    ),
    ("select o.order_id from orders o join payments p on o.customer_id = p.amount", "unknown", ["many_to_many"]),
    # one-to-one
    ("select a.order_id from orders a join orders b on a.order_id = b.order_id", "(order_id)", ["one_to_one"]),
    (
        (
            "select o.order_id, t.q from orders o join (select order_id, sum(qty) q from order_items group by 1) t "
            "on t.order_id = o.order_id"
        ),
        "(order_id)",
        ["one_to_one"],
    ),
    # composite keys: every key column must be pinned by an equality or a constant
    (
        "select o.order_id, r.rate from orders o join daily_rates r on r.day = o.created_at and r.currency = o.status",
        "(order_id)",
        ["many_to_one"],
    ),
    (
        "select o.order_id, r.currency from orders o join daily_rates r on r.day = o.created_at",
        "(currency, order_id)",
        ["many_to_many"],
    ),
    (
        "select o.order_id, r.rate from orders o join daily_rates r on r.day = o.created_at and r.currency = 'USD'",
        "(order_id)",
        ["many_to_one"],
    ),
    (
        "select o.order_id, i.qty from orders o join order_items i on i.order_id = o.order_id and i.line_no = 1",
        "(order_id)",
        ["one_to_one"],
    ),
    # USING / NATURAL
    ("select order_id, name from orders join customers using (customer_id)", "(order_id)", ["many_to_one"]),
    ("select payment_id from orders natural join payments", "(payment_id)", ["one_to_many"]),
    # join keys wrapped in expressions
    (
        "select o.order_id from orders o join customers c on o.customer_id = cast(c.customer_id as int)",
        "(order_id)",
        ["many_to_one"],
    ),
    ("select o.order_id from orders o join customers c on o.status = lower(c.email)", "unknown", ["many_to_many"]),
    # predicates in WHERE count for comma joins
    ("select o.order_id from orders o, customers c where o.customer_id = c.customer_id", "(order_id)", ["many_to_one"]),
    ("select o.order_id, c.customer_id from orders o, customers c", "(customer_id, order_id)", ["cross"]),
    ("select o.order_id from orders o cross join customers c", "unknown", ["cross"]),
    # cross join with a single-row relation preserves the grain
    (
        "select o.order_id, t.m from orders o cross join (select max(amount) m from orders) t",
        "(order_id)",
        ["many_to_one"],
    ),
    # ... and so does a single-row relation on the left, attached with ON TRUE (BigQuery's "count the input" idiom)
    (
        "select t.n, o.order_id from (select count(*) n from orders) t left join orders o on true",
        "(order_id)",
        ["one_to_many"],
    ),
    (
        "select t.n, o.order_id from (select count(*) n from orders) t join orders o on o.amount > t.n",
        "(order_id)",
        ["one_to_many"],
    ),
    # a flag column of the joined relation makes it unique, in ON or in WHERE
    (
        (
            "select o.order_id, e.type from orders o left join (select *, row_number() over (partition by user_id order by ts desc) = 1"
            " as is_latest from events) e on e.user_id = o.customer_id and e.is_latest"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "select o.order_id, e.type from orders o join (select *, row_number() over (partition by user_id order by ts desc) = 1"
            " as is_latest from events) e on e.user_id = o.customer_id where e.is_latest"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "select o.order_id, e.type from orders o join (select *, row_number() over (partition by user_id order by ts desc) = 1"
            " as is_latest from events) e on e.user_id = o.customer_id"
        ),
        "unknown",
        ["unknown"],
    ),
    # no equality at all
    (
        "select o.order_id, r.day, r.currency from orders o join daily_rates r on r.day < o.created_at",
        "(currency, day, order_id)",
        ["many_to_many"],
    ),
    # multi-way chains
    (
        (
            "select i.order_id, i.line_no, p.sku, c.name from order_items i join orders o on o.order_id = i.order_id "
            "join customers c on c.customer_id = o.customer_id join products p on p.product_id = i.product_id"
        ),
        "(line_no, order_id)",
        ["many_to_one", "many_to_one", "many_to_one"],
    ),
    (
        (
            "select c.customer_id, i.order_id, i.line_no from customers c join orders o on o.customer_id = c.customer_id "
            "join order_items i on i.order_id = o.order_id"
        ),
        "(line_no, order_id)",
        ["one_to_many", "one_to_many"],
    ),
]

UNKNOWN = [
    # neither side has a known grain
    ("select a.x from foo a join bar b on a.id = b.id", "unknown", ["unknown"]),
    # left grain unknown, lookup side unique: still safe
    (
        "select e.event_id, c.name from events e join customers c on e.user_id = c.customer_id",
        "unknown",
        ["many_to_one"],
    ),
    # left grain unknown, right side provably not unique on the join key: rows multiply
    ("select e.event_id from events e join order_items i on e.user_id = i.order_id", "unknown", ["one_to_many"]),
    # right grain unknown
    ("select o.order_id from orders o join events e on o.customer_id = e.user_id", "unknown", ["unknown"]),
    ("select o.order_id from orders o join events e on o.order_id = e.event_id", "unknown", ["unknown"]),
]

OUTER = [
    (
        "select o.*, c.name from orders o left join customers c on c.customer_id = o.customer_id",
        "(order_id)",
        ["many_to_one"],
    ),
    (
        "select o.order_id, i.line_no from orders o left join order_items i on i.order_id = o.order_id",
        "(line_no, order_id)",
        ["one_to_many"],
    ),
    # only right-side columns: unmatched orders all show (NULL, NULL), so the key is lax
    (
        "select i.order_id, i.line_no from orders o left join order_items i on i.order_id = o.order_id",
        "(line_no, order_id)?",
        ["one_to_many"],
    ),
    # ...unless NULLs are filtered out again
    (
        (
            "select i.order_id, i.line_no from orders o left join order_items i on i.order_id = o.order_id "
            "where i.order_id is not null and i.line_no is not null"
        ),
        "(line_no, order_id)",
        ["one_to_many"],
    ),
    # the right side's key is nullable after a LEFT JOIN
    (
        (
            "select c.customer_id, t.n from (select customer_id, count(*) n from orders group by 1) t "
            "left join customers c on c.customer_id = t.customer_id"
        ),
        "(customer_id)?",
        ["one_to_one"],
    ),
    # RIGHT JOIN is read from its preserved side
    (
        "select o.order_id, c.name from customers c right join orders o on o.customer_id = c.customer_id",
        "(order_id)",
        ["many_to_one"],
    ),
    (
        "select o.order_id, i.line_no from order_items i right join orders o on o.order_id = i.order_id",
        "(line_no, order_id)",
        ["one_to_many"],
    ),
    # FULL JOIN of two relations keyed on the join column: the merged column is the key
    (
        (
            "select coalesce(a.customer_id, b.customer_id) as customer_id, a.n, b.m from "
            "(select customer_id, count(*) n from orders group by 1) a full join "
            "(select customer_id, count(*) m from orders group by 1) b on a.customer_id = b.customer_id"
        ),
        "(customer_id)?",
        ["one_to_one"],
    ),
    (
        (
            "select customer_id, a.n, c.name from (select customer_id, count(*) n from orders where customer_id is not null group by 1) a "
            "full join customers c using (customer_id)"
        ),
        "(customer_id)",
        ["one_to_one"],
    ),
    (
        (
            "select a.customer_id as a_id, c.customer_id as c_id from (select customer_id, count(*) n from orders group by 1) a "
            "full join customers c on a.customer_id = c.customer_id"
        ),
        "(a_id, c_id) | (a_id)? | (c_id)?",
        ["one_to_one"],
    ),
    # a predicate on the preserved side inside ON does not filter rows
    (
        "select o.order_id, c.name from orders o left join customers c on c.customer_id = o.customer_id and o.status = 'x'",
        "(order_id)",
        ["many_to_one"],
    ),
    # a predicate on the nullable side inside ON can make it unique
    (
        "select o.order_id, i.qty from orders o left join order_items i on i.order_id = o.order_id and i.line_no = 1",
        "(order_id)",
        ["one_to_one"],
    ),
]

SPECIAL = [
    # anti-join idiom: LEFT JOIN ... WHERE right key IS NULL never multiplies rows
    (
        "select o.order_id from orders o left join payments p on p.order_id = o.order_id where p.payment_id is null",
        "(order_id)",
        ["anti"],
    ),
    (
        "select o.order_id from orders o left join order_items i on i.order_id = o.order_id where i.line_no is null",
        "(order_id)",
        ["anti"],
    ),
    # IS NULL on a nullable non-key column proves nothing about matching
    (
        "select o.order_id, p.payment_id from orders o left join payments p on p.order_id = o.order_id where p.method is null",
        "(order_id, payment_id) | (payment_id)?",
        ["one_to_many"],
    ),
    (
        "select o.* from orders o where not exists (select 1 from payments p where p.order_id = o.order_id)",
        "(order_id)",
        [],
    ),
    ("select o.* from orders o where o.customer_id in (select customer_id from customers)", "(order_id)", []),
    # as-of / SCD2 lookup: unique only if validity ranges do not overlap
    (
        (
            "select o.order_id, u.plan from orders o left join users_scd u on u.user_id = o.customer_id "
            "and o.created_at >= u.valid_from and o.created_at < u.valid_to"
        ),
        "unknown",
        ["range"],
    ),
    # lateral flatten: the element index/path extends the key
    (
        "select o.order_id, f.index, f.value from orders o, lateral flatten(input => o.status) f",
        "(index, order_id)?",
        ["explode"],
    ),
    ("select o.order_id, f.path from orders o, lateral flatten(input => o.status) f", "(order_id, path)", ["explode"]),
]


# T-EXPLODE: what is known about the rows made from one array holds per left row
EXPANDING = [
    # a generated sequence has no repeated element: the element is a key of the rows of one array
    ("select g.n from generate_series(1, 5) as g(n)", "(n)", []),
    ("select g.n from range(5) as g(n)", "(n)", []),
    ("select g.n from unnest(generate_series(1, 5)) as g(n)", "(n)", []),
    ("select g.n from unnest([1, 1, 2]) as g(n)", "unknown", []),
    ("select o.order_id, g.n from orders o cross join generate_series(1, 3) as g(n)", "(n, order_id)", ["explode"]),
    (
        "select o.order_id, g.n from orders o, unnest(generate_series(1, o.order_id % 4)) as g(n)",
        "(n, order_id)",
        ["explode"],
    ),
    (
        "select o.order_id, g.n from orders o, unnest(list_distinct([o.order_id % 2, o.order_id % 3, 1])) as g(n)",
        "(n, order_id)",
        ["explode"],
    ),
    (
        "select o.order_id, g.n from orders o, unnest(array_distinct([o.order_id % 2, o.order_id % 3, 1])) as g(n)",
        "(n, order_id)",
        ["explode"],
    ),
    # the same sequence for every row is a relation of its own: its key is a key across rows too
    (
        "select distinct o.status, g.n from orders o cross join generate_series(1, 3) as g(n)",
        "(n, status)",
        ["explode"],
    ),
    (
        (
            "select c.region, g.n, count(*) cnt from customers c cross join generate_series(1, 3) as g(n) "
            "group by c.region, g.n"
        ),
        "(n, region)",
        ["explode"],
    ),
    # ...a sequence computed from the row is not: the element alone identifies nothing
    ("select g.n from orders o, unnest(generate_series(1, o.order_id % 4)) as g(n)", "unknown", ["explode"]),
    (
        "select g.n, g.i from orders o, unnest(generate_series(o.order_id, o.order_id + 2)) with ordinality as g(n, i)",
        "unknown",
        ["explode"],
    ),
    # the position numbers every array from 1: it does not determine the element across rows
    (
        "select distinct g.i, g.x from orders o, unnest([o.order_id, o.customer_id]) with ordinality as g(x, i)",
        "(i, x)",
        ["explode"],
    ),
    (
        "select g.i, g.x, count(*) n from orders o, unnest([o.order_id, o.customer_id]) with ordinality as g(x, i) group by 1, 2",
        "(i, x)",
        ["explode"],
    ),
    (
        "select o.order_id, g.i, g.x from orders o, unnest([o.order_id, o.customer_id]) with ordinality as g(x, i)",
        "(i, order_id)",
        ["explode"],
    ),
    # an array that reads no column is the same for every row, and so is one over a single row
    (
        "select distinct g.i, g.x from orders o, unnest([7, 7, 8]) with ordinality as g(x, i)",
        "(i)",
        ["explode"],
    ),
    (
        "select g.n from (select 2 as lo, 5 as hi) p, unnest(generate_series(p.lo, p.hi)) as g(n)",
        "(n)",
        ["explode"],
    ),
    # without WITH ORDINALITY there is no position column, and no key
    ("select o.order_id, g.x from orders o, unnest([o.order_id, o.customer_id]) as g(x)", "unknown", ["explode"]),
    ("select * from unnest([1, 1]) as g(x)", "unknown", []),
    # a correlated LATERAL subquery: its key and its dependencies are per outer row
    (
        (
            "select distinct l.product_id, l.q from orders o, lateral (select product_id, sum(qty) q from order_items i "
            "where i.order_id = o.order_id group by product_id) l"
        ),
        "(product_id, q)",
        ["explode"],
    ),
    (
        (
            "select o.order_id, l.product_id, l.q from orders o, lateral (select product_id, sum(qty) q from order_items i "
            "where i.order_id = o.order_id group by product_id) l"
        ),
        "(order_id, product_id)",
        ["explode"],
    ),
]


@pytest.mark.parametrize("sql,grain,cards", EXPANDING)
def test_row_expanding_join(g, sql, grain, cards):
    assert g.grain(sql, "duckdb") == grain
    assert g.cards(sql, "duckdb") == cards


@pytest.mark.parametrize(
    "dialect,sql,grain",
    [
        ("trino", "select d from unnest(sequence(date '2024-01-01', current_date, interval '1' day)) as t(d)", "(d)"),
        ("trino", "select o.order_id, t.d from orders o cross join unnest(sequence(1, 9)) as t(d)", "(d, order_id)"),
        ("trino", "select o.order_id, t.d from orders o cross join unnest(sequence(o.order_id, 9)) as t(d)", "(d, order_id)"),
        ("trino", "select t.d from orders o cross join unnest(sequence(o.order_id, 9)) as t(d)", "unknown"),
        ("trino", "select t.d, t.i from orders o cross join unnest(sequence(1, 9)) with ordinality as t(d, i)", "unknown"),
        ("trino", "select t.x from orders o cross join unnest(array_distinct(o.status)) as t(x) where o.order_id = 1", "(x)"),
        ("trino", "select distinct t.i, t.x from orders o cross join unnest(o.status) with ordinality as t(x, i)", "(i, x)"),
        ("trino", "select * from unnest(array[1, 1]) as t(x)", "unknown"),
        ("bigquery", "select d from unnest(generate_date_array('2024-01-01', current_date())) as d", "(d)"),
        ("bigquery", "select n from unnest(generate_array(1, 10)) as n", "(n)"),
        ("bigquery", "select o.order_id, d from orders o, unnest(generate_date_array(o.created_at, current_date())) as d",
         "(d, order_id)"),
        ("bigquery", "select distinct off, x from orders o, unnest(o.status) as x with offset as off", "(off, x)"),
        ("bigquery", "select o.order_id, off, x from orders o, unnest(o.status) as x with offset as off", "(off, order_id)"),
        ("bigquery", "select ts from unnest(generate_timestamp_array('2024-01-01', '2024-01-02', interval 1 hour)) as ts",
         "(ts)"),
        ("postgres", "select g.n from generate_series(1, 10) as g(n)", "(n)"),
        ("spark", "select o.order_id, s.d from orders o lateral view explode(sequence(1, 10)) s as d", "(d, order_id)"),
        ("spark", "select s.d from orders o lateral view explode(sequence(1, o.order_id)) s as d", "unknown"),
        ("snowflake", "select distinct f.index, f.value from orders o, lateral flatten(input => o.status) f",
         "(index, value)"),
    ],
)  # fmt: skip
def test_row_expanding_join_in_other_dialects(g, dialect, sql, grain):
    assert g.grain(sql, dialect) == grain


def test_a_sequence_element_is_never_null(g):
    rel = g("select g.n from generate_series(1, 5) as g(n)", "duckdb").rel
    assert rel.props.notnull == {"n"}
    assert [sorted(k.basis) for k in rel.keys] == [["sequence"]]


def test_repeated_array_elements_are_double_counted(g):
    """Two arrays expanded side by side repeat each other's elements, with or without a position column."""
    a = g(
        "select o.customer_id, sum(a.x) sx, sum(b.y) sy from orders o, unnest([o.order_id, 1]) as a(x), "
        "unnest([o.order_id, 2]) as b(y) group by 1",
        "duckdb",
    )
    assert [i.code for i in a.issues] == ["fanout-aggregate"]
    assert "rows of a are repeated" in a.issues[0].message


R = "select o.order_id, r.rate from orders o join daily_rates r on r.day = o.created_at and "

NULL_SAFE = [
    # a = b OR (a IS NULL AND b IS NULL) is the long spelling of IS NOT DISTINCT FROM: it pins the column
    (R + "(r.currency = o.status or (r.currency is null and o.status is null))", "(order_id)", ["many_to_one"]),
    (R + "((o.status is null and r.currency is null) or o.status = r.currency)", "(order_id)", ["many_to_one"]),
    (R + "r.currency is not distinct from o.status", "(order_id)", ["many_to_one"]),
    # ... but only when the IS NULL tests are on the two compared columns
    (R + "(r.currency = o.status or (r.currency is null and o.amount is null))", "unknown", ["many_to_many"]),
    (R + "(r.currency = o.status or (r.currency is null or o.status is null))", "unknown", ["many_to_many"]),
    (R + "(r.currency = o.status or r.currency is null)", "unknown", ["many_to_many"]),
]


@pytest.mark.parametrize("sql,grain,cards", INNER + UNKNOWN + OUTER + SPECIAL + NULL_SAFE)
def test_join(g, sql, grain, cards):
    a = g(sql, "snowflake")
    assert a.error is None, a.error
    got = [j.cardinality for j in sorted(a.joins, key=lambda j: j.start or 0)]
    assert (a.grain, got) == (grain, cards)


def test_join_flags(g):
    a = g("select * from orders o join payments p on p.order_id = o.order_id")
    (j,) = a.joins
    assert j.fans_out
    assert j.severity == "warning"
    assert j.left_unique is True
    assert j.right_unique is False
    assert j.on == [("o.order_id", "p.order_id")]
    assert "p" in j.message
    assert "not unique" in j.message


def test_many_to_one_is_not_flagged(g):
    a = g("select * from orders o join customers c on c.customer_id = o.customer_id")
    (j,) = a.joins
    assert not j.fans_out
    assert j.severity == "info"
    assert j.right_unique is True


def test_unknown_join_names_the_side_without_grain(g):
    a = g("select * from orders o join events e on o.customer_id = e.user_id")
    (j,) = a.joins
    assert j.cardinality == "unknown"
    assert j.severity == "warning"
    assert "e" in j.message


def test_fanout_then_aggregate_of_the_many_side_is_fine(g):
    a = g("select o.order_id, sum(i.qty) q from orders o join order_items i on i.order_id = o.order_id group by 1")
    (j,) = a.joins
    assert j.cardinality == "one_to_many"
    assert a.grain == "(order_id)"
    assert [i.code for i in a.issues] == []


DOUBLE = [
    # a measure of the "one" side summed after the fan-out
    (
        "select o.customer_id, sum(o.amount) from orders o join order_items i on i.order_id = o.order_id group by 1",
        ["o"],
    ),
    ("select sum(o.amount) from orders o left join payments p on p.order_id = o.order_id", ["o"]),
    ("select avg(o.amount) from orders o join order_items i on i.order_id = o.order_id", ["o"]),
    ("select sum(o.amount) + sum(i.qty) from orders o join order_items i on i.order_id = o.order_id", ["o"]),
    # chained fan-outs double count the middle table too
    (
        (
            "select c.customer_id, sum(o.amount), sum(p.amount) from customers c join orders o on o.customer_id = c.customer_id "
            "join payments p on p.order_id = o.order_id group by 1"
        ),
        ["o"],
    ),
    # two independent fan-outs from the same parent multiply each other
    (
        (
            "select o.order_id, sum(i.qty), sum(p.amount) from orders o join order_items i on i.order_id = o.order_id "
            "join payments p on p.order_id = o.order_id group by 1"
        ),
        ["i", "p"],
    ),
    # the lookup side of a many-to-one join is repeated once per fact row
    ("select sum(c.customer_id) from orders o join customers c on c.customer_id = o.customer_id", ["c"]),
    (
        "select o.order_id from orders o join order_items i on i.order_id = o.order_id group by 1 having sum(o.amount) > 10",
        ["o"],
    ),
    # counting the rows of the repeated side counts the copies too
    (
        "select o.customer_id, count(o.order_id) from orders o join order_items i on i.order_id = o.order_id group by 1",
        ["o"],
    ),
    (
        "select o.customer_id, count_if(o.amount > 5) from orders o join order_items i on i.order_id = o.order_id group by 1",
        ["o"],
    ),
    (
        (
            "select o.customer_id, count(case when o.status = 'paid' then o.order_id end) from orders o "
            "join order_items i on i.order_id = o.order_id group by 1"
        ),
        ["o"],
    ),
    # COUNT(*) counts the joined rows, which is what it says; DISTINCT does not care
    (
        (
            "select o.customer_id, count(*), count(1), count(distinct o.order_id) from orders o "
            "join order_items i on i.order_id = o.order_id group by 1"
        ),
        [],
    ),
    (
        "select o.customer_id, count(i.line_no) from orders o join order_items i on i.order_id = o.order_id group by 1",
        [],
    ),
    # not double counting
    ("select sum(i.qty) from orders o join order_items i on i.order_id = o.order_id", []),
    ("select sum(o.amount) from orders o join customers c on c.customer_id = o.customer_id", []),
    (
        (
            "select sum(distinct o.amount), max(o.amount), min(o.amount), count(distinct o.order_id) from orders o "
            "join order_items i on i.order_id = o.order_id"
        ),
        [],
    ),
    ("select sum(o.amount) from orders o join order_items i on i.order_id = o.order_id and i.line_no = 1", []),
    ("select sum(o.amount) from orders o join order_items i on i.order_id = o.order_id where i.line_no = 1", []),
    ("select sum(o.amount * i.qty) from orders o join order_items i on i.order_id = o.order_id", []),
    (
        "select sum(o.amount) from orders o left join payments p on p.order_id = o.order_id where p.payment_id is null",
        [],
    ),
    (
        "select sum(o.amount) over (partition by o.customer_id) from orders o join order_items i on i.order_id = o.order_id",
        [],
    ),
    # grouping by the other side's key: each order appears once per group (date-spine pattern)
    (
        "select r.day, r.currency, sum(o.amount) from orders o join daily_rates r on r.day >= o.created_at group by 1, 2",
        [],
    ),
    ("select i.line_no, sum(o.amount) from orders o join order_items i on i.order_id = o.order_id group by 1", []),
    ("select r.day, sum(o.amount) from orders o join daily_rates r on r.day >= o.created_at group by 1", ["o"]),
    # the fanned-out side has no known grain: nothing can be claimed
    ("select sum(e.user_id) from events e join order_items i on i.order_id = e.user_id", []),
    ("select sum(o.amount) from orders o join events e on e.user_id = o.customer_id", []),
]


@pytest.mark.parametrize("sql,aliases", DOUBLE)
def test_double_counting(g, sql, aliases):
    a = g(sql)
    hits = [i for i in a.issues if i.code == "fanout-aggregate"]
    assert sorted(i.message.split("rows of ")[1].split(" ")[0] for i in hits) == aliases
    assert all(i.severity == "warning" and i.line for i in hits)


def test_double_counting_message(g):
    sql = "select o.customer_id,\n  sum(o.amount) as revenue\nfrom orders o\njoin order_items i on i.order_id = o.order_id\ngroup by 1"
    (i,) = g(sql).issues
    assert i.message == (
        "SUM(o.amount) double counts: rows of o are repeated by the one-to-many (fan-out) join with i (line 4), "
        "so values of o can be aggregated several times within one group"
    )
    assert (i.line, i.col) == (2, 3)


def test_join_tables_recorded(g):
    a = g("with o as (select * from orders) select * from o join customers c on c.customer_id = o.customer_id")
    (j,) = a.joins
    assert j.left_tables == ["orders"]
    assert j.right_tables == ["customers"]


def test_join_position_points_at_join_keyword(g):
    sql = "select *\nfrom orders o\nleft join payments p\n  on p.order_id = o.order_id"
    (j,) = g(sql).joins
    assert (j.line, j.col) == (3, 1)
    assert sql[j.start : j.start + 9] == "left join"


def test_comma_binds_looser_than_join(g):
    # a, (b RIGHT JOIN c): every (a, c) pair survives, so c's key alone is not a key
    sql = "select c.customer_id from products p, orders o right join customers c on o.customer_id = c.customer_id"
    assert g.grain(sql, "duckdb") == "unknown"
    sql = "select c.customer_id, p.product_id, o.order_id from products p, orders o right join customers c on o.customer_id = c.customer_id"
    # (order_id, product_id) is unique wherever order_id is not NULL-extended
    assert g.grain(sql, "duckdb") == "(customer_id, order_id, product_id) | (order_id, product_id)?"


def test_join_without_equality_says_so(g):
    a = g("select o.order_id, r.day from orders o join daily_rates r on r.day < o.created_at")
    assert "the join has no equality condition" in a.joins[0].message
    assert "()" not in a.joins[0].message
    b = g("select o.order_id, t.x from orders o join (select distinct amount as x from payments) t on t.x < o.amount")
    assert "((" not in b.joins[0].message


def _basis(a):
    return set().union(*[k.basis for k in a.rel.props.keys])


def test_a_key_kept_by_an_outer_join_records_what_made_the_other_side_unique(g):
    """The left key survives only because the right side is unique, so that fact belongs to its basis."""
    for kind in ("left", "inner", "full"):
        a = g(f"select o.order_id from orders o {kind} join customers c on c.customer_id = o.customer_id")
        assert any("customers" in b for b in _basis(a)), (kind, _basis(a))
    a = g("select c.customer_id from orders o right join customers c on o.order_id = c.customer_id")
    assert any("orders" in b for b in _basis(a)), _basis(a)


def test_an_assumption_behind_the_other_sides_uniqueness_is_not_lost(g):
    sql = (
        "select o.order_id from orders o left join "
        "(select md5(cast(customer_id as varchar)) as k from customers) c on c.k = o.status"
    )
    a = g(sql)
    assert a.grain == "(order_id)"
    assert "assume:hash" in _basis(a)
    from grainlint import Options, analyze

    strict = analyze(sql, g.catalog, options=Options.strict())
    assert strict.grain != "(order_id)" or "assume:hash" not in _basis(strict)


# LEAD-built validity ranges: [d, LEAD(d) OVER (PARTITION BY p ORDER BY d)) do not overlap
LEAD_RANGES = [
    # [valid_from, LEAD(valid_from)) ranges of one user do not overlap: at most one match per order
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 1, date '2100-01-01') over (partition "
            "by user_id order by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left "
            "join s on s.user_id = o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 1, date '2100-01-01') over (partition "
            "by user_id order by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o join "
            "s on s.user_id = o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    # operands swapped, >= / > spelling, strict lower bound
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 1, date '2100-01-01') over (partition "
            "by user_id order by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left "
            "join s on s.user_id = o.customer_id and o.created_at >= s.valid_from and s.nxt > o.created_at"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 1, date '2100-01-01') over (partition "
            "by user_id order by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left "
            "join s on s.user_id = o.customer_id and s.valid_from < o.created_at and o.created_at < s.nxt"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    # no default: the last range ends in NULL, and `OR nxt IS NULL` makes it open-ended
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on s.user_id "
            "= o.customer_id and s.valid_from <= o.created_at and (o.created_at < s.nxt or s.nxt is null)"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o join s on s.user_id = "
            "o.customer_id and o.created_at >= s.valid_from and (s.nxt is null or s.nxt > o.created_at)"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on s.user_id "
            "= o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    # the partition is pinned by the equality; the ranges come from a GROUP BY (Spellbook's bpt_prices)
    (
        (
            "with b as (select customer_id, created_at, sum(amount) as amt from orders group by 1, 2), p as "
            "(select customer_id, created_at, amt, lead(created_at, 1, date '2100-01-01') over (partition by "
            "customer_id order by created_at) as next_change from b) select i.order_id, i.line_no, p.amt from "
            "order_items i join orders o on o.order_id = i.order_id left join p on p.customer_id = o.customer_id "
            "and p.created_at <= o.created_at and o.created_at < p.next_change"
        ),
        "(line_no, order_id)",
        ["many_to_one", "many_to_one"],
    ),
    # a closed upper bound: the boundary day lies in two ranges
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 1, date '2100-01-01') over (partition "
            "by user_id order by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left "
            "join s on s.user_id = o.customer_id and s.valid_from <= o.created_at and o.created_at <= s.nxt"
        ),
        "unknown",
        ["range"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 1, date '2100-01-01') over (partition "
            "by user_id order by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left "
            "join s on s.user_id = o.customer_id and o.created_at between s.valid_from and s.nxt"
        ),
        "unknown",
        ["range"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on s.user_id "
            "= o.customer_id and s.valid_from <= o.created_at and (o.created_at <= s.nxt or s.nxt is null)"
        ),
        "unknown",
        ["range"],
    ),
    # an offset other than 1, a descending order, other partition or order columns: not consecutive ranges
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 2) over (partition by user_id order "
            "by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on "
            "s.user_id = o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "unknown",
        ["range"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from desc) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on "
            "s.user_id = o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "unknown",
        ["range"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by plan order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on s.user_id "
            "= o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "(order_id, plan)",  # one range per plan at most: a key with the partition, which is selected here
        ["range"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_to) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on s.user_id = "
            "o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "unknown",
        ["range"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_to) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on s.user_id "
            "= o.customer_id and s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "unknown",
        ["range"],
    ),
    # the partition is not pinned by the join: at most one range *per user* contains the value, so the
    # result is one row per order and user (the calendar-spine pattern); the join is still a fan-out
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.user_id, s.plan from orders o left join s on "
            "s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "(order_id, user_id)",
        ["many_to_many"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.user_id, s.plan from orders o join s on "
            "s.valid_from <= o.created_at and o.created_at < s.nxt and s.plan = o.status"
        ),
        "(order_id, user_id)",
        ["many_to_many"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd), days as (select d from generate_series(timestamp '2024-01-01', timestamp '2024-12-01', interval 20 day) as g(d)) "
            "select days.d, s.user_id, s.plan from days left join s on s.valid_from <= days.d and days.d < s.nxt"
        ),
        "(d, user_id)",
        ["many_to_many"],
    ),
    # ...not with a closed upper bound, and not for the preserved side of a RIGHT JOIN
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.user_id, s.plan from orders o left join s on "
            "s.valid_from <= o.created_at and o.created_at <= s.nxt"
        ),
        "unknown",
        ["many_to_many"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.user_id, s.plan from orders o right join s on "
            "s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "unknown",
        ["many_to_many"],
    ),
    # the partition column is not pinned and not selected, or the two bounds test different values
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on "
            "s.valid_from <= o.created_at and o.created_at < s.nxt"
        ),
        "unknown",
        ["many_to_many"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from, 1, date '2100-01-01') over (partition "
            "by user_id order by valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left "
            "join s on s.user_id = o.customer_id and s.valid_from <= o.created_at and current_date < s.nxt"
        ),
        "unknown",
        ["range"],
    ),
    (
        (
            "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by "
            "valid_from) as nxt from users_scd) select o.order_id, s.plan from orders o left join s on s.user_id "
            "= o.customer_id and s.valid_from <= o.created_at and (o.created_at < s.nxt or s.valid_from is null)"
        ),
        "unknown",
        ["range"],
    ),
    # (partition, order) need not be a key: tied rows get empty ranges [ts, ts), all but the last
    (
        (
            "with s as (select user_id, ts, type, lead(ts) over (partition by user_id order by ts) as nxt from "
            "events) select o.order_id, s.type from orders o left join s on s.user_id = o.customer_id and s.ts "
            "<= o.created_at and o.created_at < s.nxt"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    (
        (
            "with s as (select user_id, ts, type, lead(ts) over (partition by user_id order by ts nulls last) as nxt "
            "from events) select o.order_id, s.type from orders o left join s on s.user_id = o.customer_id and s.ts "
            "<= o.created_at and (o.created_at < s.nxt or s.nxt is null)"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
    # Spellbook's erc4626_prices: grouped by (day, token, decimals), so (token, day) is not a key
    (
        (
            "with p as (select date_trunc('day', created_at) as day, customer_id as token, status as decimals, "
            "max(amount) as price, lead(date_trunc('day', created_at), 1, current_date + interval '1' day) "
            "over (partition by customer_id order by date_trunc('day', created_at)) as next_change from orders "
            "group by 1, 2, 3) select o.order_id, p.price from orders o left join p on p.day <= o.created_at "
            "and o.created_at < p.next_change and p.token = o.customer_id"
        ),
        "(order_id)",
        ["many_to_one"],
    ),
]


@pytest.mark.parametrize("sql,grain,cards", LEAD_RANGES)
def test_lead_validity_range_join(g, sql, grain, cards):
    assert (g.grain(sql, "snowflake"), g.cards(sql, "snowflake")) == (grain, cards)


def test_lead_validity_range_is_in_the_proof_and_the_message(g):
    a = g(LEAD_RANGES[0][0], "snowflake")
    (j,) = a.joins
    assert j.right_unique is True
    assert j.severity == "info"
    assert "LEAD validity ranges [s.valid_from, s.nxt) per (s.user_id) do not overlap" in j.message
    (k,) = a.rel.keys
    assert {"LEAD validity range", "declared:users_scd"} <= set(k.basis)


def test_lead_validity_range_survives_filters_and_projection(g):
    sql = (
        "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by valid_from) as nxt "
        "from users_scd), t as (select user_id as uid, valid_from as vf, nxt as vt, plan from s where plan = 'pro') "
        "select o.order_id, t.plan from orders o left join t on t.uid = o.customer_id and t.vf <= o.created_at "
        "and (o.created_at < t.vt or t.vt is null)"
    )
    assert (g.grain(sql, "snowflake"), g.cards(sql, "snowflake")) == ("(order_id)", ["many_to_one"])


def test_lead_validity_range_is_lost_when_rows_are_repeated(g):
    sql = (
        "with s as (select user_id, valid_from, plan, lead(valid_from) over (partition by user_id order by valid_from) as nxt "
        "from users_scd), t as (select s.* from s join order_items i on i.order_id = s.user_id) "
        "select o.order_id, t.plan from orders o left join t on t.user_id = o.customer_id and t.valid_from <= o.created_at "
        "and o.created_at < t.nxt"
    )
    assert g.cards(sql, "snowflake")[-1] != "many_to_one"


ABSORBED = [
    # the point of the join: the many side is summed per row of the one side
    (
        (
            "select o.order_id, sum(i.qty) q, count(*) n, max(o.amount) m from orders o join order_items i on i.order_id = o.order_id "
            "group by 1"
        ),
        True,
    ),
    ("select o.customer_id, sum(i.qty) from orders o join order_items i on i.order_id = o.order_id group by 1", True),
    (
        "select o.customer_id, i.product_id, max(o.amount) from orders o join order_items i on i.order_id = o.order_id group by 1, 2",
        True,
    ),
    ("select distinct o.customer_id from orders o join order_items i on i.order_id = o.order_id", False),  # no GROUP BY
    # an additive aggregate reads the repeated side: a warning, with or without a GL05
    (
        "select o.customer_id, sum(o.amount) from orders o join order_items i on i.order_id = o.order_id group by 1",
        False,
    ),
    (
        "select o.customer_id, sum(o.amount * i.qty) from orders o join order_items i on i.order_id = o.order_id group by 1",
        False,
    ),
    ("select i.line_no, sum(o.amount) from orders o join order_items i on i.order_id = o.order_id group by 1", False),
    (
        "select o.customer_id, count(o.order_id) from orders o join order_items i on i.order_id = o.order_id group by 1",
        False,
    ),
    # no aggregation in this SELECT: the repeated rows are the result
    ("select o.order_id, i.qty from orders o join order_items i on i.order_id = o.order_id", False),
    (
        (
            "with j as (select o.order_id, i.qty from orders o join order_items i on i.order_id = o.order_id) "
            "select order_id, max(qty) from j group by 1"
        ),
        False,
    ),
]


@pytest.mark.parametrize("sql,absorbed", ABSORBED)
def test_fan_out_absorbed_by_group_by(g, sql, absorbed):
    a = g(sql)
    (j,) = a.joins
    assert j.cardinality == "one_to_many"
    assert j.absorbed is absorbed
    assert j.fans_out is not absorbed
    assert j.severity == ("info" if absorbed else "warning")
    assert ("absorbed by this SELECT's GROUP BY" in j.message) is absorbed
