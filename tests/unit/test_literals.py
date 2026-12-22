"""Canonical text of constants, and when two constants are provably different values."""

import pytest
from sqlglot import parse_one

from grainlint.analyzer import _all_differ, _const_key, _literal


def lit(sql: str, dialect: str = "trino") -> str | None:
    return _literal(parse_one(f"select {sql}", dialect=dialect).expressions[0])


@pytest.mark.parametrize(
    "sql,text",
    [
        ("'a'", "'a'"),
        ("1", "1"),
        ("-1", "-1"),
        ("TRUE", "TRUE"),
        ("NULL", "NULL"),
        ("CAST(NULL AS VARCHAR)", "NULL"),
        ("0xAB", "x'ab'"),
        ("X'ab'", "x'ab'"),
        ("CAST('a' AS VARCHAR)", "'a'"),
        ("CAST('abc' AS VARCHAR(1))", "CAST('abc' AS VARCHAR)"),  # truncates: not the literal itself
        ("UINT256 '0'", "CAST('0' AS UINT256)"),
        ("DATE '2024-01-01'", "CAST('2024-01-01' AS DATE)"),
        ("TRY_CAST('x' AS INTEGER)", "TRY_CAST('x' AS INT)"),
        ("a", None),
        ("1 + 1", None),
    ],
)
def test_literal_text(sql, text):
    assert lit(sql) == text


def test_bigquery_literals():
    assert lit("r'a\\b'", "bigquery") == lit("'a\\\\b'", "bigquery")
    assert lit("b'abc'", "bigquery") == "b'abc'"
    assert lit("0xAB", "bigquery") == "x'ab'"


@pytest.mark.parametrize(
    "a,b,differ",
    [
        ("'a'", "'b'", True),
        ("'a'", "'A'", True),
        ("'a'", "'a '", False),
        ("1", "2", True),
        ("1", "1.0", False),
        ("1", "1e0", False),
        ("0.1", "0.10000000000000000001", False),
        ("1", "'1'", False),
        ("TRUE", "FALSE", True),
        ("0xAB", "0xab", False),
        ("0xAB", "0x0AB", False),
        ("0xAB", "0xAC", True),
        ("UINT256 '1'", "2", True),
        ("UINT256 '1'", "UINT256 '01'", False),
        ("DATE '2024-01-01'", "DATE '2024-01-02'", True),
        ("DATE '2024-01-01'", "DATE '2024-1-1'", False),
        ("TIMESTAMP '2024-01-01'", "TIMESTAMP '2024-01-01 00:00:00'", False),
        ("TIMESTAMP '2024-01-01 00:00:01'", "TIMESTAMP '2024-01-01 00:00:00'", True),
        ("DATE '2024-01-01'", "'2024-01-02'", False),
        ("CAST('1.5' AS DOUBLE)", "CAST('2.5' AS DOUBLE)", False),  # not a form whose value is read here
        ("TRY_CAST('1' AS INTEGER)", "TRY_CAST('2' AS INTEGER)", False),
        ("NULL", "1", True),
        ("NULL", "NULL", False),
    ],
)
def test_provably_different(a, b, differ):
    assert _all_differ([lit(a), lit(b)]) is differ
    assert _all_differ([lit(b), lit(a)]) is differ


def test_const_key_of_unknown_text():
    assert _const_key(None) is None
    assert _const_key("CAST('x' AS GEOMETRY)") is None
    assert not _all_differ(["'a'", None])
    assert _all_differ(["'a'", "NULL", "'b'"])
    assert not _all_differ(["'a'", "NULL", "1"])
