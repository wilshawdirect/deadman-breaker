"""Operator-presence dead-man switch.

A human operator must call :meth:`Presence.checkin` at least once per ``window``. When the last check-in is
older than the window the operator counts as absent. The check is fail closed: no check-in ever, an unreadable
or corrupt store, and a check-in dated in the future all read as "absent", never as "present".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from ._util import check_span, clean_identity
from .audit import AuditLog
from .clock import Clock, parse_iso, read_clock, to_iso, utc_now
from .errors import OperatorAbsentError, StoreError
from .store import Store

KEY = "presence"


class PresenceCode(StrEnum):
    OK = "ok"
    NEVER_CHECKED_IN = "never_checked_in"
    EXPIRED = "expired"
    CLOCK_SKEW = "clock_skew"
    STORE_ERROR = "store_error"


@dataclass(frozen=True)
class PresenceStatus:
    """The answer to "is the operator here?", with the reason. Truthy when present."""

    present: bool
    code: PresenceCode
    detail: str
    window: timedelta
    last_checkin: datetime | None = None
    checked_in_by: str | None = None
    age: timedelta | None = None

    def __bool__(self) -> bool:
        return self.present


class Presence:
    """Dead-man switch over a :class:`Store` section.

    ``window`` is how long a check-in stays fresh. The edge is inclusive: a check-in exactly ``window`` old still
    counts, one microsecond older does not. ``max_clock_skew`` is how far in the future a stored check-in may be
    dated (clocks of different processes differ a little) before it is distrusted.
    """

    def __init__(
        self,
        store: Store,
        window: timedelta,
        *,
        clock: Clock | None = None,
        audit: AuditLog | None = None,
        max_clock_skew: timedelta = timedelta(seconds=60),
    ) -> None:
        check_span(window, "window")
        if max_clock_skew < timedelta(0):
            raise ValueError("max_clock_skew must not be negative")
        self.store = store
        self.window = window
        self.clock: Clock = clock or utc_now
        self._audit = audit
        self._skew = max_clock_skew

    def _now(self) -> datetime:
        return read_clock(self.clock)

    def checkin(self, who: str = "operator") -> datetime:
        """Record that the operator is here, now. Raises :class:`StoreError` if it could not be recorded."""
        who = clean_identity(who, "who")
        now = self._now()

        def apply(doc: dict[str, Any]) -> None:
            doc[KEY] = {"last_checkin": to_iso(now), "by": who}
            if self._audit is not None:
                self._audit.append("checkin", by=who, window_s=self.window.total_seconds())

        self.store.mutate(apply)
        return now

    def status(self) -> PresenceStatus:
        """Never raises for store problems: they come back as ``present=False, code=STORE_ERROR``."""
        now = self._now()
        try:
            doc = self.store.read()
        except StoreError as exc:
            return PresenceStatus(False, PresenceCode.STORE_ERROR, f"presence store unavailable: {exc}", self.window)
        return self.status_in(doc, now)

    def status_in(self, doc: dict[str, Any], now: datetime) -> PresenceStatus:
        """The status as seen in an already-loaded document (the gate calls this under its own lock)."""
        try:
            last, who = self._load(doc)
        except StoreError as exc:
            return PresenceStatus(False, PresenceCode.STORE_ERROR, f"presence store unavailable: {exc}", self.window)
        if last is None:
            return PresenceStatus(
                False, PresenceCode.NEVER_CHECKED_IN, "the operator has never checked in", self.window
            )
        age = now - last
        if age < -self._skew:
            return PresenceStatus(
                False,
                PresenceCode.CLOCK_SKEW,
                f"last check-in is dated {-age} in the future; refusing to trust it",
                self.window,
                last,
                who,
                age,
            )
        if age > self.window:
            return PresenceStatus(
                False,
                PresenceCode.EXPIRED,
                f"last check-in was {age} ago, longer than the {self.window} window",
                self.window,
                last,
                who,
                age,
            )
        return PresenceStatus(
            True, PresenceCode.OK, f"checked in {age} ago (window {self.window})", self.window, last, who, age
        )

    @staticmethod
    def _load(doc: dict[str, Any]) -> tuple[datetime | None, str | None]:
        if KEY not in doc:
            return None, None
        section = doc[KEY]  # present but null (or any non-object) is corruption, not "never checked in"
        try:
            if not isinstance(section, dict):
                raise ValueError("section is not an object")
            raw_time, who = section["last_checkin"], section["by"]
            if not isinstance(raw_time, str) or not isinstance(who, str):
                raise ValueError("fields have the wrong type")
            return parse_iso(raw_time), who
        except (KeyError, ValueError) as exc:
            raise StoreError(f"presence state is corrupt: {exc}") from exc

    def is_present(self) -> bool:
        """True only with a fresh check-in. Any problem reads as False."""
        return self.status().present

    def require_presence(self) -> PresenceStatus:
        """Return the status when the operator is present; otherwise raise :class:`OperatorAbsentError`."""
        status = self.status()
        if not status.present:
            raise OperatorAbsentError(status)
        return status
