"""deadman-breaker: guardrails for autonomous programs that can spend money or take irreversible actions.

Three composable pieces, standard library only:

* :class:`Presence`       an operator dead-man switch (check in or the guard closes)
* :class:`CircuitBreaker` a rolling-loss breaker that latches and needs a two-step human reset
* :class:`Gate`           approve-before-spend with limits, reason codes and an audit trail

plus the plumbing: :class:`JsonFileStore` / :class:`MemoryStore`, :class:`AuditLog`, :class:`ManualClock`.
"""

from .audit import AuditLog, VerifyReport
from .breaker import (
    BreakerCode,
    BreakerState,
    BreakerStatus,
    CircuitBreaker,
    ResetRequest,
    Verdict,
)
from .clock import Clock, ManualClock, utc_now
from .errors import (
    ApprovalError,
    AuditError,
    BreakerTrippedError,
    DeadmanError,
    GateError,
    OperatorAbsentError,
    Reason,
    ResetError,
    ResetReason,
    SpendRefusedError,
    StoreError,
)
from .gate import Decision, DecisionState, Gate, Outcome, Usage
from .presence import Presence, PresenceCode, PresenceStatus
from .store import JsonFileStore, MemoryStore, Store

__version__ = "0.1.0"

__all__ = [
    "ApprovalError",
    "AuditError",
    "AuditLog",
    "BreakerCode",
    "BreakerState",
    "BreakerStatus",
    "BreakerTrippedError",
    "CircuitBreaker",
    "Clock",
    "Decision",
    "DecisionState",
    "DeadmanError",
    "Gate",
    "GateError",
    "JsonFileStore",
    "ManualClock",
    "MemoryStore",
    "OperatorAbsentError",
    "Outcome",
    "Presence",
    "PresenceCode",
    "PresenceStatus",
    "Reason",
    "ResetError",
    "ResetReason",
    "ResetRequest",
    "SpendRefusedError",
    "Store",
    "StoreError",
    "Usage",
    "Verdict",
    "VerifyReport",
    "__version__",
    "utc_now",
]
