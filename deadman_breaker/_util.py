"""Small shared helpers: amounts, durations and identities."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal, InvalidOperation, localcontext

_MAX_ABS = Decimal("1e18")
_MAX_PLACES = 18
_DURATION_ALL = re.compile(r"(?:\d+(?:\.\d+)?[smhdw])+")
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)([smhdw])")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86_400, "w": 604_800}

Amount = int | float | str | Decimal


def to_decimal(value: Amount, name: str = "amount") -> Decimal:
    """Convert an amount to an exact, finite ``Decimal``.

    Floats go through ``str`` so that ``0.1`` means one tenth, not the binary approximation. NaN, infinities,
    bools, absurd magnitudes and more than 18 decimal places are refused (they would make sums inexact).
    """
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise TypeError(f"{name} must be an int, float, str or Decimal, not {type(value).__name__}")
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{name} is not a number: {value!r}") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be finite")
    if number.copy_abs() >= _MAX_ABS:
        raise ValueError(f"{name} is out of range (absolute value must be below 1e18)")
    exponent = number.as_tuple().exponent
    if isinstance(exponent, int) and -exponent > _MAX_PLACES:
        raise ValueError(f"{name} has more than {_MAX_PLACES} decimal places")
    return number


def fmt_decimal(value: Decimal) -> str:
    """Plain (non-exponent) string form, used when persisting."""
    return "0" if value == 0 else format(value, "f")


def sum_decimals(values: Iterable[Decimal]) -> Decimal:
    """Exact sum (a wide context, so long sums of 18-place numbers never round)."""
    with localcontext() as ctx:
        ctx.prec = 80
        total = Decimal(0)
        for value in values:
            total = total + value
    return total


def add_decimals(a: Decimal, b: Decimal) -> Decimal:
    """Exact ``a + b`` (plain ``+`` rounds to the context precision of 28 digits)."""
    return sum_decimals((a, b))


def sub_decimals(a: Decimal, b: Decimal) -> Decimal:
    """Exact ``a - b``."""
    return sum_decimals((a, b.copy_negate()))


MAX_SPAN = timedelta(days=36_500)  # 100 years: far beyond any sensible window, far below datetime overflow


def check_span(value: timedelta, name: str) -> timedelta:
    """A positive duration of at most 100 years (huge spans overflow ``datetime`` arithmetic later)."""
    if value <= timedelta(0):
        raise ValueError(f"{name} must be positive")
    if value > MAX_SPAN:
        raise ValueError(f"{name} is longer than 100 years")
    return value


def parse_duration(text: str) -> timedelta:
    """Parse ``"90s"``, ``"15m"``, ``"4h"``, ``"7d"``, ``"2w"`` or a combination such as ``"1h30m"``."""
    cleaned = text.strip().lower()
    if not _DURATION_ALL.fullmatch(cleaned):
        raise ValueError(f"not a duration: {text!r} (examples: 30s, 15m, 4h, 7d, 1h30m)")
    try:
        seconds = sum(float(num) * _UNIT_SECONDS[unit] for num, unit in _DURATION_PART.findall(cleaned))
        span = timedelta(seconds=seconds)
    except OverflowError:
        raise ValueError(f"duration is too large: {text!r}") from None
    if span <= timedelta(0):
        raise ValueError(f"a duration must be positive: {text!r}")
    if span > MAX_SPAN:
        raise ValueError(f"a duration must be at most 100 years: {text!r}")
    return span


def clean_identity(value: str, name: str = "identity") -> str:
    """Validate a human identity string (a label the caller chooses, not an authenticated principal)."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= 80:
        raise ValueError(f"{name} must be 1 to 80 characters")
    if not cleaned.isprintable():
        raise ValueError(f"{name} must not contain control characters")
    return cleaned


def same_identity(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def clean_text(value: str, name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{name} must not be empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{name} is longer than {max_len} characters")
    return cleaned
