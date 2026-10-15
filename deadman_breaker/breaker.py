"""Rolling-loss circuit breaker with a latching trip and a two-step human reset.

Record realised outcomes with :meth:`CircuitBreaker.record` (positive = gain, negative = loss). When the net
result over the rolling window is a loss of at least ``threshold`` the breaker TRIPS. A tripped breaker stays
tripped: later gains, the passage of time and a restart change nothing. Only an explicit two-step human reset
(:meth:`request_reset` then :meth:`confirm_reset` with a one-time code) closes it again.

Fail closed: if the store is unreadable, corrupt or inconsistent, :meth:`allowed` says no and says why.

Order of operations matters here. An outcome and the trip it causes are saved FIRST; only then are they written to
the audit log. If the audit write fails the state is not rolled back: the trip stands, ``trip_unlogged`` stays set,
:meth:`allowed` keeps saying no, and the trip line is retried on the next call.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from . import _clockmark
from ._util import (
    Amount,
    check_span,
    clean_identity,
    clean_text,
    fmt_decimal,
    same_identity,
    sum_decimals,
    to_decimal,
)
from .audit import AuditLog
from .clock import Clock, ensure_aware, parse_iso, read_clock, to_iso, utc_now
from .errors import BreakerTrippedError, ResetError, ResetReason, StoreError
from .store import Store

KEY = "breaker"
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no I, L, O, 0 or 1: easy to read out loud
_CODE_LEN = 8


class BreakerState(StrEnum):
    CLOSED = "closed"
    TRIPPED = "tripped"


class BreakerCode(StrEnum):
    OK = "ok"
    TRIPPED = "tripped"
    STORE_ERROR = "store_error"
    CLOCK_SKEW = "clock_skew"


@dataclass(frozen=True)
class Verdict:
    """The answer to "may I proceed?". Truthy when allowed, so ``if breaker.allowed():`` works."""

    ok: bool
    code: BreakerCode
    detail: str

    def __bool__(self) -> bool:
        return self.ok


@dataclass(frozen=True)
class BreakerStatus:
    state: BreakerState
    net: Decimal  # net outcome over the rolling window; negative = net loss
    loss: Decimal  # max(0, -net)
    threshold: Decimal
    window: timedelta
    tripped_at: datetime | None
    reset_pending: bool
    reset_expires_at: datetime | None
    clock_behind: bool = False  # the clock reads earlier than the latest time this store has seen
    trip_logged: bool = True  # False while a trip has been saved but its audit line has not been written


@dataclass(frozen=True)
class ResetRequest:
    """Returned to whoever starts a reset. Deliver ``code`` to the confirming human out of band."""

    code: str = field(repr=False)
    requested_by: str
    requested_at: datetime
    expires_at: datetime


# -- persisted shape ------------------------------------------------------------------------------------------


@dataclass
class _Event:
    seq: int  # monotonic, never reused; the reset baseline is a seq, so back-dated outcomes cannot dodge it
    at: datetime
    amount: Decimal
    note: str | None


@dataclass
class _Pending:
    requested_by: str
    requested_at: datetime
    expires_at: datetime
    salt: str
    code_hash: str
    attempts: int


@dataclass
class _State:
    tripped: bool = False
    events: list[_Event] = field(default_factory=list)
    tripped_at: datetime | None = None
    trip_loss: Decimal | None = None
    trip_unlogged: bool = False
    pending: _Pending | None = None
    resets: int = 0
    last_reset: dict[str, str] | None = None
    last_seq: int = 0
    reset_after_seq: int = 0


def _bad(message: str) -> StoreError:
    return StoreError(f"breaker state is corrupt: {message}")


def _field(raw: dict[str, Any], key: str, kind: type) -> Any:
    if key not in raw:
        raise _bad(f"missing {key!r}")
    value = raw[key]
    right_type = type(value) is int if kind is int else isinstance(value, kind)  # a bool is not an int here
    if not right_type:
        raise _bad(f"{key!r} has the wrong type")
    return value


def _opt_count(raw: dict[str, Any], key: str) -> int:
    value = raw.get(key, 0)
    if type(value) is not int or value < 0:
        raise _bad(f"{key!r} must be a non-negative integer")
    return value


def _stamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise _bad(f"{name} is not a timestamp")
    try:
        return parse_iso(value)
    except ValueError:
        raise _bad(f"{name} is not a valid timestamp") from None


def _money(value: Any, name: str) -> Decimal:
    if not isinstance(value, str):
        raise _bad(f"{name} is not an amount string")
    try:
        return to_decimal(value, name)
    except (ValueError, TypeError):
        raise _bad(f"{name} is not a valid amount") from None


def _parse_state(raw: Any) -> _State:
    if not isinstance(raw, dict):  # includes a present-but-null section
        raise _bad("the section is not an object")
    mode = _field(raw, "state", str)
    if mode not in ("closed", "tripped"):
        raise _bad(f"unknown state {mode!r}")
    state = _State(tripped=mode == "tripped")
    unnumbered: list[_Event] = []
    for item in _field(raw, "events", list):
        if not isinstance(item, dict):
            raise _bad("an event is not an object")
        note = item.get("note")
        if note is not None and not isinstance(note, str):
            raise _bad("an event note is not a string")
        seq = item.get("seq", 0)
        if type(seq) is not int or seq < 0:
            raise _bad("an event seq must be a non-negative integer")
        event = _Event(seq, _stamp(item.get("at"), "event.at"), _money(item.get("amount"), "event.amount"), note)
        state.events.append(event)
        if seq == 0:
            unnumbered.append(event)
    state.resets = _field(raw, "resets", int)
    state.reset_after_seq = _opt_count(raw, "reset_after_seq")
    state.last_seq = max(_opt_count(raw, "last_seq"), state.reset_after_seq, *(e.seq for e in state.events), 0)
    for event in unnumbered:  # a store written before events were numbered: number them now, oldest first
        state.last_seq += 1
        event.seq = state.last_seq
    if raw.get("last_reset") is not None:
        last = raw["last_reset"]
        if not isinstance(last, dict) or not all(isinstance(v, str) for v in last.values()):
            raise _bad("last_reset is malformed")
        state.last_reset = dict(last)
    if state.tripped:
        state.tripped_at = _stamp(raw.get("tripped_at"), "tripped_at")
        state.trip_loss = _money(raw.get("trip_loss"), "trip_loss")
    unlogged = raw.get("trip_unlogged", False)
    if type(unlogged) is not bool or (unlogged and not state.tripped):
        raise _bad("trip_unlogged must be a boolean and only set while tripped")
    state.trip_unlogged = unlogged
    pending = raw.get("pending_reset")
    if pending is not None:
        if not state.tripped:
            raise _bad("a reset is pending but the breaker is not tripped")
        if not isinstance(pending, dict):
            raise _bad("pending_reset is not an object")
        state.pending = _Pending(
            requested_by=_field(pending, "requested_by", str),
            requested_at=_stamp(pending.get("requested_at"), "pending_reset.requested_at"),
            expires_at=_stamp(pending.get("expires_at"), "pending_reset.expires_at"),
            salt=_field(pending, "salt", str),
            code_hash=_field(pending, "code_hash", str),
            attempts=_field(pending, "attempts", int),
        )
    return state


def _load_state(doc: dict[str, Any]) -> _State:
    """The breaker section of ``doc``: absent means a fresh breaker, present-but-null means corruption."""
    if KEY not in doc:
        return _State()
    return _parse_state(doc[KEY])


def _dump_state(state: _State) -> dict[str, Any]:
    out: dict[str, Any] = {
        "state": "tripped" if state.tripped else "closed",
        "events": [
            {
                "seq": e.seq,
                "at": to_iso(e.at),
                "amount": fmt_decimal(e.amount),
                **({"note": e.note} if e.note else {}),
            }
            for e in state.events
        ],
        "last_seq": state.last_seq,
        "reset_after_seq": state.reset_after_seq,
        "resets": state.resets,
        "last_reset": state.last_reset,
        "trip_unlogged": state.trip_unlogged,
        "pending_reset": None,
    }
    if state.tripped and state.tripped_at is not None and state.trip_loss is not None:
        out["tripped_at"] = to_iso(state.tripped_at)
        out["trip_loss"] = fmt_decimal(state.trip_loss)
    if state.pending is not None:
        p = state.pending
        out["pending_reset"] = {
            "requested_by": p.requested_by,
            "requested_at": to_iso(p.requested_at),
            "expires_at": to_iso(p.expires_at),
            "salt": p.salt,
            "code_hash": p.code_hash,
            "attempts": p.attempts,
        }
    return out


def _normalise_code(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch.isalnum())


def _hash_code(salt: str, code: str) -> str:
    return hashlib.sha256(f"{salt}:{_normalise_code(code)}".encode("utf-8", "surrogatepass")).hexdigest()


def _random_code() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LEN))
    return f"{raw[:4]}-{raw[4:]}"


def _loss_of(net: Decimal) -> Decimal:
    return net.copy_negate() if net < 0 else Decimal(0)


# -- the breaker ----------------------------------------------------------------------------------------------


class CircuitBreaker:
    """Rolling-loss breaker over a :class:`Store` section.

    ``threshold`` is the rolling net loss at which the breaker trips: a loss of exactly ``threshold`` trips it.
    An outcome counts while it is at most ``window`` old (inclusive, like the presence window).

    Reset policy: ``reset_ttl`` is how long a reset code stays valid, ``max_reset_attempts`` wrong codes void the
    pending request, and ``require_distinct_people`` demands that the person who requests the reset and the
    person who confirms it are different (identities are labels you pass in, compared case-insensitively).

    Clock policy: every time the breaker prunes aged-out outcomes it records the time it saw in the store. If the
    clock later reads earlier than that mark by more than ``clock_allowance`` (5 minutes by default) the breaker
    does not trust it: it stops pruning, and :meth:`allowed` says no with code ``clock_skew`` until the clock
    catches up (outcomes are still recorded, and a tripped breaker still reports ``tripped``).
    """

    def __init__(
        self,
        store: Store,
        threshold: Amount,
        window: timedelta = timedelta(days=7),
        *,
        clock: Clock | None = None,
        audit: AuditLog | None = None,
        require_distinct_people: bool = False,
        reset_ttl: timedelta = timedelta(minutes=15),
        max_reset_attempts: int = 3,
        max_clock_skew: timedelta = timedelta(seconds=60),
        clock_allowance: timedelta = timedelta(minutes=5),
        code_source: Callable[[], str] | None = None,
    ) -> None:
        self._threshold = to_decimal(threshold, "threshold")
        if self._threshold <= 0:
            raise ValueError("threshold must be positive")
        check_span(window, "window")
        check_span(reset_ttl, "reset_ttl")
        if max_reset_attempts < 1:
            raise ValueError("max_reset_attempts must be at least 1")
        if max_clock_skew < timedelta(0):
            raise ValueError("max_clock_skew must not be negative")
        if clock_allowance < timedelta(0):
            raise ValueError("clock_allowance must not be negative")
        self.store = store
        self.window = window
        self.clock: Clock = clock or utc_now
        self._audit = audit
        self._distinct = require_distinct_people
        self._reset_ttl = reset_ttl
        self._max_attempts = max_reset_attempts
        self._skew = max_clock_skew
        self._allowance = clock_allowance
        self._code_source = code_source or _random_code

    @property
    def threshold(self) -> Decimal:
        return self._threshold

    def _now(self) -> datetime:
        return read_clock(self.clock)

    def _log(self, event: str, **fields: Any) -> None:
        if self._audit is not None:
            self._audit.append(event, **fields)

    def _log_safely(self, event: str, **fields: Any) -> StoreError | None:
        """Write an audit line; return the failure instead of raising (the caller has state to save first)."""
        try:
            self._log(event, **fields)
        except StoreError as exc:
            return exc
        return None

    # -- numbers ------------------------------------------------------------------------------------------

    def _counted(self, state: _State, now: datetime) -> list[_Event]:
        cutoff = now - self.window
        return [e for e in state.events if e.at >= cutoff and e.seq > state.reset_after_seq]

    def _net(self, state: _State, now: datetime) -> Decimal:
        return sum_decimals(e.amount for e in self._counted(state, now))

    def _status(self, state: _State, now: datetime, behind: bool = False) -> BreakerStatus:
        net = self._net(state, now)
        pending = state.pending
        return BreakerStatus(
            state=BreakerState.TRIPPED if state.tripped else BreakerState.CLOSED,
            net=net,
            loss=_loss_of(net),
            threshold=self._threshold,
            window=self.window,
            tripped_at=state.tripped_at,
            reset_pending=pending is not None,
            reset_expires_at=pending.expires_at if pending is not None else None,
            clock_behind=behind,
            trip_logged=not state.trip_unlogged,
        )

    def _needs_write(self, state: _State, now: datetime) -> bool:
        if state.tripped:
            return state.trip_unlogged and self._audit is not None
        return _loss_of(self._net(state, now)) >= self._threshold

    def _settle(self, state: _State, now: datetime) -> StoreError | None:
        """Trip ``state`` in place if the rolling loss has reached the threshold, then try to write the trip line.

        The state change comes first and is never undone: if the audit line cannot be written the trip stays,
        ``trip_unlogged`` stays set (so it is retried), and the failure is returned for the caller to raise.
        """
        if not state.tripped:
            loss = _loss_of(self._net(state, now))
            if loss < self._threshold:
                return None
            state.tripped, state.tripped_at, state.trip_loss, state.pending = True, now, loss, None
            state.trip_unlogged = self._audit is not None
        if state.trip_unlogged and self._audit is not None:
            failure = self._log_safely("trip", **self._trip_fields(state))
            if failure is None:
                state.trip_unlogged = False
            return failure
        return None

    def _trip_fields(self, state: _State) -> dict[str, Any]:
        loss = state.trip_loss if state.trip_loss is not None else Decimal(0)
        return {
            "loss": loss,
            "net": loss.copy_negate(),
            "threshold": self._threshold,
            "window_s": self.window.total_seconds(),
            "tripped_at": state.tripped_at,
        }

    # -- recording and evaluating -------------------------------------------------------------------------

    def record(self, amount: Amount, at: datetime | None = None, note: str | None = None) -> BreakerStatus:
        """Record a realised outcome (positive = gain, negative = loss) and trip at once if the limit is reached.

        ``at`` defaults to now. It must be timezone-aware and not further in the future than ``max_clock_skew``.
        Outcomes older than the window are dropped from the store as they age out.

        The outcome (and the trip it causes, if any) is saved first and written to the audit log second. If the
        audit log cannot be written this raises :class:`AuditError` AFTER the state was saved: the outcome is
        recorded, a trip stands, and a trip line that was not written is retried by the next call.
        """
        value = to_decimal(amount)
        now = self._now()
        when = now if at is None else ensure_aware(at)
        if when > now + self._skew:
            raise ValueError("an outcome cannot be dated in the future")
        text = None if note is None else clean_text(note, "note", 200)

        def apply(doc: dict[str, Any]) -> tuple[BreakerStatus, StoreError | None]:
            state = _load_state(doc)
            behind = _clockmark.behind(doc, now, self._allowance)
            state.last_seq += 1
            state.events.append(_Event(state.last_seq, when, value, text))
            if not behind:  # prune only with a clock that is not behind the latest time this store has seen
                cutoff = now - self.window
                state.events = [e for e in state.events if e.at >= cutoff]
                _clockmark.advance(doc, now)
            failure = self._log_safely("outcome", outcome_seq=state.last_seq, amount=value, at=when, note=text)
            failure = self._settle(state, now) or failure
            doc[KEY] = _dump_state(state)
            return self._status(state, now, behind), failure

        status, failure = self.store.mutate(apply)
        if failure is not None:
            raise failure
        return status

    def status(self) -> BreakerStatus:
        """Read-only view of the stored state. Does not trip anything. Raises :class:`StoreError`."""
        now = self._now()
        doc = self.store.read()
        return self._status(_load_state(doc), now, _clockmark.behind(doc, now, self._allowance))

    def evaluate(self) -> BreakerStatus:
        """Trip (and persist the latch) if the rolling loss has reached the threshold, then report.

        Normally :meth:`record` already did this; evaluating is for a periodic check and for outcomes written by
        another process. It also retries a trip line that could not be written earlier. It only writes when it has
        something to settle, and it never un-trips. Raises :class:`StoreError` if the store cannot be read.
        """
        now = self._now()
        doc = self.store.read()
        state = _load_state(doc)
        if not self._needs_write(state, now):
            return self._status(state, now, _clockmark.behind(doc, now, self._allowance))

        def settle(doc: dict[str, Any]) -> BreakerStatus:
            current = _load_state(doc)
            self._settle(current, now)  # a log failure is kept in trip_unlogged, not raised: the trip must stand
            doc[KEY] = _dump_state(current)
            return self._status(current, now, _clockmark.behind(doc, now, self._allowance))

        return self.store.mutate(settle)

    def verdict_in(self, doc: dict[str, Any], now: datetime) -> Verdict:
        """The verdict as seen in an already-loaded document, settling a trip in it if needed.

        The gate calls this under its own lock when it shares this breaker's store, so the answer and the action
        it permits come from the same locked document. Changes are made to ``doc`` only; the caller saves them.
        """
        try:
            state = _load_state(doc)
            if self._needs_write(state, now):
                self._settle(state, now)
                doc[KEY] = _dump_state(state)
            status = self._status(state, now, _clockmark.behind(doc, now, self._allowance))
        except StoreError as exc:
            return Verdict(False, BreakerCode.STORE_ERROR, f"breaker state unavailable, failing closed: {exc}")
        return self._verdict(status)

    def _verdict(self, status: BreakerStatus) -> Verdict:
        if status.state is BreakerState.TRIPPED:
            when = to_iso(status.tripped_at) if status.tripped_at else "an unknown time"
            note = "" if status.trip_logged else " (the trip is not yet in the audit log; it will be retried)"
            return Verdict(
                False,
                BreakerCode.TRIPPED,
                f"breaker tripped at {when}; it stays tripped until a human completes a two-step reset{note}",
            )
        if status.clock_behind:
            return Verdict(
                False,
                BreakerCode.CLOCK_SKEW,
                "the clock reads earlier than the latest time this store has seen; refusing to trust the window",
            )
        return Verdict(
            True,
            BreakerCode.OK,
            f"closed: rolling loss {fmt_decimal(status.loss)} is below the threshold {fmt_decimal(self._threshold)}",
        )

    def allowed(self) -> Verdict:
        """May an action proceed? Falsy if tripped, if the clock cannot be trusted, or if the store is unreadable."""
        try:
            status = self.evaluate()
        except StoreError as exc:
            return Verdict(False, BreakerCode.STORE_ERROR, f"breaker state unavailable, failing closed: {exc}")
        return self._verdict(status)

    def require_allowed(self) -> Verdict:
        """Return the verdict when allowed; otherwise raise :class:`BreakerTrippedError`."""
        verdict = self.allowed()
        if not verdict.ok:
            raise BreakerTrippedError(verdict)
        return verdict

    # -- two-step reset -----------------------------------------------------------------------------------

    def request_reset(self, by: str) -> ResetRequest:
        """Step one: a human asks to reset a tripped breaker and gets a one-time code.

        Hand the code to the person who will confirm, through a channel the guarded process cannot read. Only a
        salted hash of it is stored. A new request replaces (and invalidates) an earlier pending one.
        """
        who = clean_identity(by, "by")
        now = self._now()
        code = self._code_source()
        if len(_normalise_code(code)) < 6:
            raise ValueError("a reset code must have at least 6 letters or digits")
        salt = secrets.token_hex(8)

        def apply(doc: dict[str, Any]) -> ResetRequest | ResetError:
            state = _load_state(doc)
            if not state.tripped:
                self._refuse("reset_refused", who, ResetReason.NOT_TRIPPED)
                return ResetError(ResetReason.NOT_TRIPPED, "the breaker is not tripped; there is nothing to reset")
            expires = now + self._reset_ttl
            state.pending = _Pending(who, now, expires, salt, _hash_code(salt, code), 0)
            doc[KEY] = _dump_state(state)
            self._log("reset_requested", by=who, expires_at=expires)
            return ResetRequest(code=code, requested_by=who, requested_at=now, expires_at=expires)

        result = self.store.mutate(apply)
        if isinstance(result, ResetError):
            raise result
        return result

    def confirm_reset(self, by: str, code: str) -> BreakerStatus:
        """Step two: a human presents the one-time code. On success the breaker closes.

        The reset records a baseline, the highest outcome sequence number so far: outcomes up to it stay in the store
        (they are evidence) but no longer count, so the breaker does not re-trip on the same losses. Anything recorded
        afterwards counts as usual, whatever timestamp it carries, because the baseline is a sequence number and not
        a time. A wrong code is refused and counted; after ``max_reset_attempts`` wrong codes the pending request
        is voided and a new one is needed.
        """
        who = clean_identity(by, "by")
        if not isinstance(code, str):
            raise TypeError("code must be a string")
        now = self._now()

        def apply(doc: dict[str, Any]) -> BreakerStatus | ResetError:
            state = _load_state(doc)
            pending = state.pending
            failure: tuple[ResetReason, str] | None = None
            changed = False
            if not state.tripped:
                failure = (ResetReason.NOT_TRIPPED, "the breaker is not tripped; there is nothing to reset")
            elif pending is None:
                failure = (ResetReason.NO_REQUEST, "no reset has been requested (or it was voided)")
            elif now > pending.expires_at:
                state.pending, changed = None, True
                failure = (ResetReason.EXPIRED, "the reset request has expired; request a new one")
            elif self._distinct and same_identity(who, pending.requested_by):
                failure = (ResetReason.SAME_PERSON, "the confirmer must be a different person from the requester")
            elif not hmac.compare_digest(
                _hash_code(pending.salt, code).encode(), pending.code_hash.encode("utf-8", "replace")
            ):
                pending.attempts += 1
                changed = True
                if pending.attempts >= self._max_attempts:
                    state.pending = None
                    failure = (ResetReason.TOO_MANY_ATTEMPTS, "too many wrong codes; the request is voided")
                else:
                    failure = (ResetReason.BAD_CODE, "the reset code is wrong")
            if failure is not None:
                if changed:
                    doc[KEY] = _dump_state(state)
                self._refuse("reset_refused", who, failure[0])
                return ResetError(*failure)
            assert pending is not None  # narrowed by the checks above
            if state.trip_unlogged and self._audit is not None:
                self._audit.append("trip", **self._trip_fields(state))  # strict: the trip is logged before it is reset
            state.last_reset = {
                "by": who,
                "requested_by": pending.requested_by,
                "at": to_iso(now),
                "previous_trip_at": to_iso(state.tripped_at) if state.tripped_at else "",
                "net_at_reset": fmt_decimal(self._net(state, now)),
                "baseline_seq": str(state.last_seq),
            }
            state.tripped, state.tripped_at, state.trip_loss, state.pending = False, None, None, None
            state.trip_unlogged = False
            state.reset_after_seq = state.last_seq  # outcomes are kept; those up to here no longer count
            state.resets += 1
            doc[KEY] = _dump_state(state)
            self._log("reset_confirmed", by=who, requested_by=pending.requested_by, baseline_seq=state.reset_after_seq)
            return self._status(state, now)

        result = self.store.mutate(apply)
        if isinstance(result, ResetError):
            raise result
        return result

    def _refuse(self, event: str, by: str, reason: ResetReason) -> None:
        """Log a refusal. Best effort: a refusal stands even when the log is unavailable."""
        self._log_safely(event, by=by, reason=reason)
