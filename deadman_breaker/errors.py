"""Exceptions and reason codes.

Everything this library raises on purpose derives from :class:`DeadmanError`, so a caller that wants to treat
"the guard said no, or could not answer" uniformly can catch that one class.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from .breaker import Verdict
    from .presence import PresenceStatus


class Reason(StrEnum):
    """Why a gate check was denied, or why a gate operation (approve, spend, release) was refused."""

    OPERATOR_ABSENT = "operator_absent"
    BREAKER_TRIPPED = "breaker_tripped"
    SINGLE_LIMIT = "single_limit"
    DAILY_LIMIT = "daily_limit"
    STORE_ERROR = "store_error"
    CLOCK_SKEW = "clock_skew"
    # lifecycle refusals (approve / spend / release)
    UNKNOWN_DECISION = "unknown_decision"
    NOT_ALLOWED = "not_allowed"
    NOT_APPROVED = "not_approved"
    ALREADY_APPROVED = "already_approved"
    ALREADY_SPENT = "already_spent"
    RELEASED = "released"
    EXPIRED = "expired"
    SELF_APPROVAL = "self_approval"


class ResetReason(StrEnum):
    """Why a breaker reset request or confirmation was refused."""

    NOT_TRIPPED = "not_tripped"
    NO_REQUEST = "no_request"
    EXPIRED = "expired"
    BAD_CODE = "bad_code"
    TOO_MANY_ATTEMPTS = "too_many_attempts"
    SAME_PERSON = "same_person"


class DeadmanError(Exception):
    """Base class for every error this library raises on purpose."""


class StoreError(DeadmanError):
    """The state store (or the audit log) is unreadable, corrupt, locked or unwritable.

    Callers must treat this as "deny": the guard cannot prove it is safe to proceed.
    """


class AuditError(StoreError):
    """The audit log could not be appended to. Operations that must be logged fail closed on this."""


class OperatorAbsentError(DeadmanError):
    """:meth:`Presence.require_presence` found no fresh operator check-in."""

    def __init__(self, status: PresenceStatus) -> None:
        super().__init__(status.detail)
        self.status = status


class BreakerTrippedError(DeadmanError):
    """:meth:`CircuitBreaker.require_allowed` found the breaker tripped (or unreadable)."""

    def __init__(self, verdict: Verdict) -> None:
        super().__init__(verdict.detail)
        self.verdict = verdict


class ResetError(DeadmanError):
    """A breaker reset request or confirmation was refused."""

    def __init__(self, reason: ResetReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class GateError(DeadmanError):
    """A gate operation was refused. ``reason`` is machine readable."""

    def __init__(self, reason: Reason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


class ApprovalError(GateError):
    """:meth:`Gate.approve` refused."""


class SpendRefusedError(GateError):
    """:meth:`Gate.spend` refused. Nothing was spent and the caller must not act."""
