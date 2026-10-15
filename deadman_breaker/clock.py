"""Pluggable clock: any zero-argument callable that returns a timezone-aware ``datetime``."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """The default clock."""
    return datetime.now(UTC)


def ensure_aware(value: datetime) -> datetime:
    """Return ``value`` converted to UTC. A naive datetime is ambiguous, so it is refused."""
    if not isinstance(value, datetime):
        raise TypeError(f"expected a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetimes are not accepted; use a timezone-aware datetime")
    return value.astimezone(UTC)


def read_clock(clock: Clock) -> datetime:
    """Call ``clock`` and normalise the result to an aware UTC datetime."""
    return ensure_aware(clock())


def to_iso(value: datetime) -> str:
    """Serialise an aware datetime as ISO 8601 UTC with microseconds."""
    return ensure_aware(value).isoformat(timespec="microseconds")


def parse_iso(text: str) -> datetime:
    """Inverse of :func:`to_iso`. Raises ``ValueError`` for anything that is not an aware timestamp."""
    return ensure_aware(datetime.fromisoformat(text))


class ManualClock:
    """A clock you move by hand. Deterministic tests and demos; also handy for replaying a log."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = ensure_aware(start) if start is not None else datetime(2030, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        """Move forward (or backward, for a negative delta) and return the new time."""
        self._now = self._now + delta
        return self._now

    def set(self, when: datetime) -> datetime:
        self._now = ensure_aware(when)
        return self._now
