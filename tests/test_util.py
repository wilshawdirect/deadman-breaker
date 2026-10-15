from datetime import timedelta
from decimal import Decimal

import pytest

from deadman_breaker._util import (
    clean_identity,
    clean_text,
    fmt_decimal,
    parse_duration,
    same_identity,
    sum_decimals,
    to_decimal,
)


@pytest.mark.parametrize(
    "value, expected",
    [(5, "5"), ("12.50", "12.50"), (0.1, "0.1"), (Decimal("3.25"), "3.25"), (" 7 ", "7"), (-2, "-2"), ("1e3", "1E+3")],
)
def test_to_decimal_accepts_numbers(value, expected):
    assert to_decimal(value) == Decimal(expected)


def test_float_means_the_decimal_you_typed():
    assert to_decimal(0.1) + to_decimal(0.2) == to_decimal(0.3)


@pytest.mark.parametrize("value", [True, False, None, [1], {"a": 1}, b"5"])
def test_to_decimal_rejects_wrong_types(value):
    with pytest.raises(TypeError):
        to_decimal(value)


@pytest.mark.parametrize(
    "value", ["abc", "", "1,5", float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", "sNaN"]
)
def test_to_decimal_rejects_non_numbers_and_non_finite(value):
    with pytest.raises(ValueError):
        to_decimal(value)


def test_to_decimal_rejects_absurd_magnitudes():
    with pytest.raises(ValueError):
        to_decimal("1e18")
    with pytest.raises(ValueError):
        to_decimal("-1e999999")
    assert to_decimal("999999999999999999") == Decimal("999999999999999999")


def test_to_decimal_limits_decimal_places():
    assert to_decimal("0." + "0" * 17 + "1") > 0  # 18 places
    with pytest.raises(ValueError):
        to_decimal("0." + "0" * 18 + "1")  # 19 places
    with pytest.raises(ValueError):
        to_decimal(1e-20)


def test_error_names_the_argument():
    with pytest.raises(ValueError, match="threshold"):
        to_decimal("x", "threshold")


def test_fmt_decimal_is_plain_and_normalises_zero():
    assert fmt_decimal(Decimal("1E+3")) == "1000"
    assert fmt_decimal(Decimal("-0")) == "0"
    assert fmt_decimal(Decimal("0.50")) == "0.50"


def test_sum_decimals_is_exact_for_wide_numbers():
    big = Decimal("999999999999999999.999999999999999999")
    assert sum_decimals([big] * 3) == Decimal("2999999999999999999.999999999999999997")
    assert sum_decimals([]) == 0


@pytest.mark.parametrize(
    "text, seconds",
    [
        ("30s", 30),
        ("15m", 900),
        ("4h", 14400),
        ("7d", 604800),
        ("2w", 1209600),
        ("1h30m", 5400),
        (" 2H ", 7200),
        ("1.5h", 5400),
    ],
)
def test_parse_duration(text, seconds):
    assert parse_duration(text) == timedelta(seconds=seconds)


@pytest.mark.parametrize("text", ["", "10", "m", "1x", "-5m", "5 m", "0s", "1h-1m", "abc", "1.h"])
def test_parse_duration_rejects_garbage(text):
    with pytest.raises(ValueError):
        parse_duration(text)


def test_clean_identity():
    assert clean_identity("  op-1 ") == "op-1"
    for bad in ("", "   ", "x" * 81, "a\nb", "a\x00b"):
        with pytest.raises(ValueError):
            clean_identity(bad)
    with pytest.raises(TypeError):
        clean_identity(5)  # type: ignore[arg-type]


def test_same_identity_ignores_case_and_padding():
    assert same_identity(" Op-A", "op-a ")
    assert not same_identity("op-a", "op-b")


def test_clean_text_limits():
    assert clean_text(" hi ", "purpose", 5) == "hi"
    with pytest.raises(ValueError):
        clean_text("  ", "purpose", 5)
    with pytest.raises(ValueError):
        clean_text("toolong", "purpose", 5)
    with pytest.raises(TypeError):
        clean_text(None, "purpose", 5)  # type: ignore[arg-type]
