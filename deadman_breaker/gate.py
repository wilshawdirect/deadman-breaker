"""Approve-before-spend gate.

``Gate.check(amount, purpose)`` asks these questions, in this order, and answers ALLOW or DENY with a reason code:

1. Can every piece of state be read?                      -> ``store_error``
2. Can the clock be trusted (not behind the store)?       -> ``clock_skew``
3. Is the operator present (fresh check-in)?              -> ``operator_absent``
4. Is the circuit breaker closed?                         -> ``breaker_tripped``
5. Is the amount within ``max_single``?                   -> ``single_limit``
6. Does it fit in what is left of ``max_daily``?          -> ``daily_limit``

An ALLOW is only a reservation. A human must ``approve`` it, and ``spend`` refuses anything that is not approved
(it also asks questions 1 to 4 and 6 again, because the world may have changed since the check). Nothing here
moves money: ``spend`` is the permission slip and the bookkeeping, and the caller performs the action only if it
returns.

Every check, approval, spend, release and every refusal is appended to the audit log when one is given. A
permission that cannot be logged is not granted: if the log is unavailable, ``check`` denies with ``store_error``.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from . import _clockmark
from ._util import (
    Amount,
    add_decimals,
    check_span,
    clean_identity,
    clean_text,
    fmt_decimal,
    same_identity,
    sub_decimals,
    sum_decimals,
    to_decimal,
)
from .audit import AuditLog
from .breaker import BreakerCode, CircuitBreaker, Verdict
from .clock import Clock, parse_iso, read_clock, to_iso
from .errors import ApprovalError, GateError, Reason, SpendRefusedError, StoreError
from .presence import Presence, PresenceCode, PresenceStatus
from .store import Store

KEY = "gate"
_MAX_PURPOSE = 500
_MAX_DENIED_KEPT = 100  # denials are in the audit log; the state file only keeps the latest ones for lookup
_UNKNOWN = (Reason.UNKNOWN_DECISION, "there is no such decision (or it is too old to be kept)")
_BEHIND = "the clock reads earlier than the latest time this store has seen; refusing to trust the windows"


class Outcome(StrEnum):
    ALLOW = "allow"
    DENY = "deny"


class DecisionState(StrEnum):
    DENIED = "denied"
    PENDING = "pending"  # allowed, waiting for a human
    APPROVED = "approved"
    SPENT = "spent"
    RELEASED = "released"
    EXPIRED = "expired"


@dataclass(frozen=True)
class Decision:
    """A snapshot of one gate decision at the moment it was returned."""

    id: str
    outcome: Outcome
    reason: Reason | None
    detail: str
    amount: Decimal
    purpose: str
    requester: str | None
    created_at: datetime
    expires_at: datetime
    state: DecisionState
    approved_by: str | None = None
    approved_at: datetime | None = None
    spent_at: datetime | None = None
    released_at: datetime | None = None

    @property
    def allowed(self) -> bool:
        return self.outcome is Outcome.ALLOW

    @property
    def approved(self) -> bool:
        return self.approved_by is not None

    @property
    def spent(self) -> bool:
        return self.spent_at is not None


@dataclass(frozen=True)
class Usage:
    """Budget accounting over the daily window. ``used = spent + reserved``."""

    spent: Decimal
    reserved: Decimal
    limit: Decimal

    @property
    def used(self) -> Decimal:
        return sum_decimals((self.spent, self.reserved))

    @property
    def remaining(self) -> Decimal:
        left = sub_decimals(self.limit, self.used)
        return left if left > 0 else Decimal(0)


@dataclass
class _Rec:
    id: str
    outcome: Outcome
    reason: Reason | None
    detail: str
    amount: Decimal
    purpose: str
    requester: str | None
    created_at: datetime
    expires_at: datetime
    approved_by: str | None = None
    approved_at: datetime | None = None
    spent_at: datetime | None = None
    released_at: datetime | None = None


def _bad(message: str) -> StoreError:
    return StoreError(f"gate state is corrupt: {message}")


def _opt_str(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is not None and not isinstance(value, str):
        raise _bad(f"{key!r} is not a string")
    return value


def _stamp(raw: dict[str, Any], key: str, *, required: bool) -> datetime | None:
    value = raw.get(key)
    if value is None:
        if required:
            raise _bad(f"missing {key!r}")
        return None
    if not isinstance(value, str):
        raise _bad(f"{key!r} is not a timestamp")
    try:
        return parse_iso(value)
    except ValueError:
        raise _bad(f"{key!r} is not a valid timestamp") from None


def _parse_rec(rec_id: str, raw: Any) -> _Rec:
    if not isinstance(raw, dict):
        raise _bad("a decision is not an object")
    try:
        outcome = Outcome(raw.get("outcome"))
        reason_raw = raw.get("reason")
        reason = Reason(reason_raw) if reason_raw is not None else None
    except ValueError:
        raise _bad("a decision has an unknown outcome or reason") from None
    amount_raw, purpose, detail = raw.get("amount"), raw.get("purpose"), raw.get("detail")
    if not isinstance(amount_raw, str) or not isinstance(purpose, str) or not isinstance(detail, str):
        raise _bad("a decision has a malformed field")
    try:
        amount = to_decimal(amount_raw)
    except (ValueError, TypeError):
        raise _bad("a decision has an invalid amount") from None
    created = _stamp(raw, "created_at", required=True)
    expires = _stamp(raw, "expires_at", required=True)
    assert created is not None and expires is not None
    return _Rec(
        id=rec_id,
        outcome=outcome,
        reason=reason,
        detail=detail,
        amount=amount,
        purpose=purpose,
        requester=_opt_str(raw, "requester"),
        created_at=created,
        expires_at=expires,
        approved_by=_opt_str(raw, "approved_by"),
        approved_at=_stamp(raw, "approved_at", required=False),
        spent_at=_stamp(raw, "spent_at", required=False),
        released_at=_stamp(raw, "released_at", required=False),
    )


def _dump_rec(rec: _Rec) -> dict[str, Any]:
    def ts(value: datetime | None) -> str | None:
        return to_iso(value) if value is not None else None

    return {
        "outcome": rec.outcome.value,
        "reason": rec.reason.value if rec.reason else None,
        "detail": rec.detail,
        "amount": fmt_decimal(rec.amount),
        "purpose": rec.purpose,
        "requester": rec.requester,
        "created_at": ts(rec.created_at),
        "expires_at": ts(rec.expires_at),
        "approved_by": rec.approved_by,
        "approved_at": ts(rec.approved_at),
        "spent_at": ts(rec.spent_at),
        "released_at": ts(rec.released_at),
    }


def _load_gate(doc: dict[str, Any]) -> dict[str, _Rec]:
    """The gate section of ``doc``: absent means no decisions yet, present-but-null means corruption."""
    if KEY not in doc:
        return {}
    raw = doc[KEY]
    if not isinstance(raw, dict) or not isinstance(raw.get("decisions"), dict):
        raise _bad("the section is malformed")
    return {rec_id: _parse_rec(rec_id, item) for rec_id, item in raw["decisions"].items()}


def _dump_gate(recs: dict[str, _Rec]) -> dict[str, Any]:
    return {"decisions": {rec_id: _dump_rec(rec) for rec_id, rec in recs.items()}}


@dataclass
class _Env:
    """What presence and the breaker said, gathered under the gate's lock when they share its store."""

    presence_code: PresenceCode
    presence_detail: str
    breaker_code: BreakerCode
    breaker_detail: str

    def first_failure(self, gate_clock_behind: bool) -> tuple[Reason, str] | None:
        if self.presence_code is PresenceCode.STORE_ERROR:
            return Reason.STORE_ERROR, self.presence_detail
        if self.breaker_code is BreakerCode.STORE_ERROR:
            return Reason.STORE_ERROR, self.breaker_detail
        if gate_clock_behind:
            return Reason.CLOCK_SKEW, _BEHIND
        if self.presence_code is PresenceCode.CLOCK_SKEW:
            return Reason.CLOCK_SKEW, self.presence_detail
        if self.breaker_code is BreakerCode.CLOCK_SKEW:
            return Reason.CLOCK_SKEW, self.breaker_detail
        if self.presence_code is not PresenceCode.OK:
            return Reason.OPERATOR_ABSENT, self.presence_detail
        if self.breaker_code is not BreakerCode.OK:
            return Reason.BREAKER_TRIPPED, self.breaker_detail
        return None


@dataclass
class _Outside:
    """Answers from presence / the breaker when they use a different store than the gate (read before the lock)."""

    presence: PresenceStatus | None = None
    verdict: Verdict | None = None


@dataclass
class _Outcome:
    """What a locked section decided: a value to return or a refusal to raise (kept apart so refusals persist)."""

    decision: Decision | None = None
    refusal: tuple[Reason, str] | None = None


class Gate:
    """Approve-before-spend gate over presence, a breaker and spending limits.

    ``max_single`` and ``max_daily`` are inclusive ceilings (an amount equal to the limit passes). The daily budget
    is a rolling ``daily_window`` (24 h by default): an allowed decision reserves its amount at once, the
    reservation becomes spent on :meth:`spend`, and an unspent reservation frees itself after ``decision_ttl`` or
    on :meth:`release`. ``store`` defaults to ``presence.store`` and ``clock`` to ``presence.clock``.

    When ``presence`` and ``breaker`` use the very same store object as the gate, their answers are taken from the
    same locked document as the decision they permit, so a trip or an expired check-in cannot slip in between the
    check and the action. If they use a different store, they are asked just before the gate's lock is taken.

    Clock policy: the gate remembers the latest time it has seen in its store and prunes only with a clock that is
    not behind it. If the clock reads earlier than that mark by more than ``clock_allowance`` (5 minutes by default)
    ``check`` denies and ``spend`` refuses with ``clock_skew`` until the clock catches up.

    The gate cannot tell who is calling. If the guarded program holds the gate object it can call ``approve``
    itself, so give the guarded program only ``check`` and ``spend`` (and run ``approve`` in the operator's own
    process). With ``forbid_self_approval`` a decision whose ``requester`` equals the approver is refused.
    """

    def __init__(
        self,
        presence: Presence,
        breaker: CircuitBreaker,
        max_single: Amount,
        max_daily: Amount,
        *,
        store: Store | None = None,
        audit: AuditLog | None = None,
        clock: Clock | None = None,
        decision_ttl: timedelta = timedelta(hours=1),
        daily_window: timedelta = timedelta(hours=24),
        forbid_self_approval: bool = True,
        clock_allowance: timedelta = timedelta(minutes=5),
    ) -> None:
        self._max_single = to_decimal(max_single, "max_single")
        self._max_daily = to_decimal(max_daily, "max_daily")
        if self._max_single <= 0 or self._max_daily <= 0:
            raise ValueError("max_single and max_daily must be positive")
        check_span(decision_ttl, "decision_ttl")
        check_span(daily_window, "daily_window")
        if clock_allowance < timedelta(0):
            raise ValueError("clock_allowance must not be negative")
        self.presence = presence
        self.breaker = breaker
        self.store: Store = store if store is not None else presence.store
        self.clock: Clock = clock or presence.clock
        self._audit = audit
        self._ttl = decision_ttl
        self._window = daily_window
        self._forbid_self = forbid_self_approval
        self._allowance = clock_allowance
        self._presence_shared = presence.store is self.store
        self._breaker_shared = breaker.store is self.store

    # -- helpers ------------------------------------------------------------------------------------------

    def _now(self) -> datetime:
        return read_clock(self.clock)

    def _outside(self) -> _Outside:
        """Ask presence / the breaker now, but only those that do not share the gate's store."""
        return _Outside(
            None if self._presence_shared else self.presence.status(),
            None if self._breaker_shared else self.breaker.allowed(),
        )

    def _env_in(self, doc: dict[str, Any], now: datetime, outside: _Outside) -> _Env:
        """Presence and breaker as seen from the locked ``doc`` (or from ``outside`` for separate stores)."""
        presence = outside.presence if outside.presence is not None else self.presence.status_in(doc, now)
        verdict = outside.verdict if outside.verdict is not None else self.breaker.verdict_in(doc, now)
        return _Env(presence.code, presence.detail, verdict.code, verdict.detail)

    def _begin(self, doc: dict[str, Any], recs: dict[str, _Rec], now: datetime) -> bool:
        """Housekeeping at the start of a locked section. Returns True if the clock is behind the store's mark.

        Pruning happens only with a trustworthy clock, and records the time it pruned at, so a clock that jumps
        forward and is then set back cannot make spent money look unspent.
        """
        behind = _clockmark.behind(doc, now, self._allowance)
        if not behind:
            self._prune(recs, now)
            _clockmark.advance(doc, now)
        return behind

    def _log(self, event: str, **fields: Any) -> None:
        """Strict: a failure raises :class:`AuditError`, which aborts the surrounding store transaction."""
        if self._audit is not None:
            self._audit.append(event, **fields)

    def _log_best_effort(self, event: str, **fields: Any) -> None:
        """For refusals and denials: they stand even if they cannot be logged."""
        try:
            self._log(event, **fields)
        except StoreError:
            pass

    def _state_of(self, rec: _Rec, now: datetime) -> DecisionState:
        if rec.outcome is Outcome.DENY:
            return DecisionState.DENIED
        if rec.spent_at is not None:
            return DecisionState.SPENT
        if rec.released_at is not None:
            return DecisionState.RELEASED
        if now > rec.expires_at:
            return DecisionState.EXPIRED
        return DecisionState.APPROVED if rec.approved_by is not None else DecisionState.PENDING

    def _snapshot(self, rec: _Rec, now: datetime) -> Decision:
        return Decision(
            id=rec.id,
            outcome=rec.outcome,
            reason=rec.reason,
            detail=rec.detail,
            amount=rec.amount,
            purpose=rec.purpose,
            requester=rec.requester,
            created_at=rec.created_at,
            expires_at=rec.expires_at,
            state=self._state_of(rec, now),
            approved_by=rec.approved_by,
            approved_at=rec.approved_at,
            spent_at=rec.spent_at,
            released_at=rec.released_at,
        )

    def _usage(self, recs: dict[str, _Rec], now: datetime, *, exclude: str | None = None) -> Usage:
        cutoff = now - self._window
        spent: list[Decimal] = []
        reserved: list[Decimal] = []
        for rec in recs.values():
            if rec.id == exclude:
                continue
            state = self._state_of(rec, now)
            if state is DecisionState.SPENT and rec.spent_at is not None and rec.spent_at >= cutoff:
                spent.append(rec.amount)
            elif state in (DecisionState.PENDING, DecisionState.APPROVED) and rec.created_at >= cutoff:
                reserved.append(rec.amount)
        return Usage(sum_decimals(spent), sum_decimals(reserved), self._max_daily)

    def _prune(self, recs: dict[str, _Rec], now: datetime) -> None:
        horizon = now - self._window - self._ttl
        for rec_id in list(recs):
            rec = recs[rec_id]
            stamps = (rec.created_at, rec.approved_at, rec.spent_at, rec.released_at)
            if max(s for s in stamps if s is not None) < horizon:
                del recs[rec_id]
        denied = sorted((r for r in recs.values() if r.outcome is Outcome.DENY), key=lambda r: r.created_at)
        for rec in denied[:-_MAX_DENIED_KEPT]:
            del recs[rec.id]

    def _terminal_refusal(self, rec: _Rec, now: datetime, verb: str) -> tuple[Reason, str] | None:
        """Refusals shared by approve, spend and release: the decision is no longer live."""
        state = self._state_of(rec, now)
        if rec.outcome is Outcome.DENY:
            return Reason.NOT_ALLOWED, f"a denied decision cannot be {verb} ({rec.reason})"
        if state is DecisionState.SPENT:
            return Reason.ALREADY_SPENT, "the decision has already been spent"
        if state is DecisionState.RELEASED:
            return Reason.RELEASED, "the decision was released"
        if state is DecisionState.EXPIRED:
            return Reason.EXPIRED, "the decision has expired; ask the gate again"
        return None

    # -- check --------------------------------------------------------------------------------------------

    def check(self, amount: Amount, purpose: str, *, requester: str | None = None) -> Decision:
        """Ask for permission to spend ``amount``. Returns ALLOW or DENY(reason); never raises for guard failures.

        ``ValueError`` / ``TypeError`` are raised for a malformed request (non-positive amount, empty purpose):
        those are programming errors, not guard decisions.
        """
        value = to_decimal(amount)
        if value <= 0:
            raise ValueError("amount must be positive")
        what = clean_text(purpose, "purpose", _MAX_PURPOSE)
        who = clean_identity(requester, "requester") if requester is not None else None
        now = self._now()
        outside = self._outside()
        rec_id = secrets.token_hex(6)

        def apply(doc: dict[str, Any]) -> Decision:
            recs = _load_gate(doc)
            behind = self._begin(doc, recs, now)
            env = self._env_in(doc, now, outside)
            failure = env.first_failure(behind)
            if failure is None and value > self._max_single:
                failure = (
                    Reason.SINGLE_LIMIT,
                    f"{fmt_decimal(value)} is above the single-spend limit {fmt_decimal(self._max_single)}",
                )
            if failure is None:
                usage = self._usage(recs, now)
                if add_decimals(usage.used, value) > self._max_daily:
                    failure = (
                        Reason.DAILY_LIMIT,
                        f"{fmt_decimal(value)} does not fit: {fmt_decimal(usage.used)} of the daily limit "
                        f"{fmt_decimal(self._max_daily)} is already used",
                    )
            rec = _Rec(
                id=rec_id,
                outcome=Outcome.DENY if failure else Outcome.ALLOW,
                reason=failure[0] if failure else None,
                detail=failure[1] if failure else "within limits; waiting for human approval",
                amount=value,
                purpose=what,
                requester=who,
                created_at=now,
                expires_at=now + self._ttl,
            )
            fields = {
                "decision": rec_id,
                "outcome": rec.outcome,
                "reason": rec.reason,
                "amount": value,
                "purpose": what,
                "requester": who,
            }
            if failure is None:
                self._log("check", **fields)  # strict: no log, no permission
            else:
                self._log_best_effort("check", **fields)
            recs[rec_id] = rec
            if not behind:
                self._prune(recs, now)  # again, so the cap on kept denials includes this one
            doc[KEY] = _dump_gate(recs)
            return self._snapshot(rec, now)

        try:
            return self.store.mutate(apply)
        except StoreError as exc:
            detail = f"gate state or audit log unavailable, failing closed: {exc}"
            self._log_best_effort(
                "check", decision=rec_id, outcome=Outcome.DENY, reason=Reason.STORE_ERROR, amount=value, purpose=what
            )
            return Decision(
                id=rec_id,
                outcome=Outcome.DENY,
                reason=Reason.STORE_ERROR,
                detail=detail,
                amount=value,
                purpose=what,
                requester=who,
                created_at=now,
                expires_at=now + self._ttl,
                state=DecisionState.DENIED,
            )

    # -- approve ------------------------------------------------------------------------------------------

    def approve(self, decision_id: str, approver: str) -> Decision:
        """A human signs off an ALLOW. Raises :class:`ApprovalError` for anything that cannot be approved."""
        who = clean_identity(approver, "approver")
        now = self._now()

        def apply(doc: dict[str, Any]) -> _Outcome:
            recs = _load_gate(doc)
            self._begin(doc, recs, now)
            rec = recs.get(decision_id) if isinstance(decision_id, str) else None
            refusal = _UNKNOWN if rec is None else self._terminal_refusal(rec, now, "approved")
            if rec is not None and refusal is None:
                if rec.approved_by is not None:
                    refusal = (Reason.ALREADY_APPROVED, f"already approved by {rec.approved_by}")
                elif self._forbid_self and rec.requester is not None and same_identity(who, rec.requester):
                    refusal = (Reason.SELF_APPROVAL, "the requester cannot approve their own request")
            if refusal is not None:
                doc[KEY] = _dump_gate(recs)
                self._log_best_effort("approve_refused", decision=decision_id, approver=who, reason=refusal[0])
                return _Outcome(refusal=refusal)
            assert rec is not None
            rec.approved_by, rec.approved_at = who, now
            self._log("approve", decision=rec.id, approver=who, amount=rec.amount)
            doc[KEY] = _dump_gate(recs)
            return _Outcome(decision=self._snapshot(rec, now))

        result = self.store.mutate(apply)
        if result.refusal is not None:
            raise ApprovalError(*result.refusal)
        assert result.decision is not None
        return result.decision

    # -- spend --------------------------------------------------------------------------------------------

    def spend(self, decision_id: str) -> Decision:
        """Consume an approved decision. Raises :class:`SpendRefusedError` unless it is allowed to proceed.

        Besides "approved, unexpired and unspent" it re-checks presence, the breaker, the clock and the limits.
        When presence and the breaker share the gate's store that re-check reads the same locked document the spend
        is recorded in. Act only if this returns; each decision can be spent once.
        """
        now = self._now()
        outside = self._outside()

        def apply(doc: dict[str, Any]) -> _Outcome:
            recs = _load_gate(doc)
            behind = self._begin(doc, recs, now)
            rec = recs.get(decision_id) if isinstance(decision_id, str) else None
            refusal = _UNKNOWN if rec is None else self._terminal_refusal(rec, now, "spent")
            if rec is not None and refusal is None:
                if rec.approved_by is None:
                    refusal = (Reason.NOT_APPROVED, "a human has not approved this decision")
                else:
                    refusal = self._env_in(doc, now, outside).first_failure(behind)
                if refusal is None and rec.amount > self._max_single:
                    refusal = (Reason.SINGLE_LIMIT, "the amount is now above the single-spend limit")
                if refusal is None and add_decimals(self._usage(recs, now, exclude=rec.id).used, rec.amount) > (
                    self._max_daily
                ):
                    refusal = (Reason.DAILY_LIMIT, "the daily limit would be exceeded")
            if refusal is not None:
                doc[KEY] = _dump_gate(recs)
                self._log_best_effort("spend_refused", decision=decision_id, reason=refusal[0])
                return _Outcome(refusal=refusal)
            assert rec is not None
            rec.spent_at = now
            self._log("spend", decision=rec.id, approver=rec.approved_by, amount=rec.amount, purpose=rec.purpose)
            doc[KEY] = _dump_gate(recs)
            return _Outcome(decision=self._snapshot(rec, now))

        try:
            result = self.store.mutate(apply)
        except StoreError as exc:
            self._log_best_effort("spend_refused", decision=decision_id, reason=Reason.STORE_ERROR)
            raise SpendRefusedError(Reason.STORE_ERROR, f"gate state or audit log unavailable: {exc}") from exc
        if result.refusal is not None:
            raise SpendRefusedError(*result.refusal)
        assert result.decision is not None
        return result.decision

    # -- release and inspection ---------------------------------------------------------------------------

    def release(self, decision_id: str, by: str) -> Decision:
        """Give back an unspent reservation (pending or approved) so its amount is free again."""
        who = clean_identity(by, "by")
        now = self._now()

        def apply(doc: dict[str, Any]) -> _Outcome:
            recs = _load_gate(doc)
            self._begin(doc, recs, now)
            rec = recs.get(decision_id) if isinstance(decision_id, str) else None
            refusal = _UNKNOWN if rec is None else self._terminal_refusal(rec, now, "released")
            if refusal is not None:
                doc[KEY] = _dump_gate(recs)
                self._log_best_effort("release_refused", decision=decision_id, by=who, reason=refusal[0])
                return _Outcome(refusal=refusal)
            assert rec is not None
            rec.released_at = now
            self._log("release", decision=rec.id, by=who, amount=rec.amount)
            doc[KEY] = _dump_gate(recs)
            return _Outcome(decision=self._snapshot(rec, now))

        result = self.store.mutate(apply)
        if result.refusal is not None:
            raise GateError(*result.refusal)
        assert result.decision is not None
        return result.decision

    def get(self, decision_id: str) -> Decision | None:
        """The current snapshot of a decision, or None if unknown. Raises :class:`StoreError`."""
        now = self._now()
        rec = _load_gate(self.store.read()).get(decision_id)
        return None if rec is None else self._snapshot(rec, now)

    def usage(self) -> Usage:
        """Budget accounting over the daily window. Raises :class:`StoreError`."""
        now = self._now()
        return self._usage(_load_gate(self.store.read()), now)
