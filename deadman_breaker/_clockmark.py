"""A persisted high-water mark of the latest time any guard has seen.

Windows are measured with the caller's clock, and the guards prune history that has aged out of a window. If the
clock jumps forward and a guard prunes, then the clock is set back, the pruned history is gone and the limits it
protected look unused. So every mutation that prunes also records the time it pruned at (``doc["clock"]``), and
every guard distrusts a clock that reads earlier than that mark by more than an allowance: it denies (``clock_skew``)
instead of trusting the old window. Going back to a sane clock then needs the clock to catch up, or an operator to
check the clock and delete the ``clock`` section of the state file.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .clock import parse_iso, to_iso
from .errors import StoreError

KEY = "clock"


def read_mark(doc: dict[str, Any]) -> datetime | None:
    """The latest time recorded in ``doc``, or None if none was. A present but malformed mark is a StoreError."""
    if KEY not in doc:
        return None
    section = doc[KEY]
    raw = section.get("max_seen") if isinstance(section, dict) else None
    if not isinstance(raw, str):
        raise StoreError("clock mark is corrupt: expected {'max_seen': <timestamp>}")
    try:
        return parse_iso(raw)
    except ValueError:
        raise StoreError("clock mark is corrupt: max_seen is not a valid timestamp") from None


def behind(doc: dict[str, Any], now: datetime, allowance: timedelta) -> bool:
    """True when ``now`` is earlier than the recorded mark by more than ``allowance``."""
    mark = read_mark(doc)
    return mark is not None and now < mark - allowance


def advance(doc: dict[str, Any], now: datetime) -> None:
    """Record ``now`` as the latest time seen, if it is later than the mark. Call only when not :func:`behind`."""
    mark = read_mark(doc)
    if mark is None or now > mark:
        doc[KEY] = {"max_seen": to_iso(now)}
