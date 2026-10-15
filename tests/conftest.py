import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from deadman_breaker import AuditLog, CircuitBreaker, Gate, ManualClock, MemoryStore, Presence  # noqa: E402


@pytest.fixture
def clock():
    return ManualClock()


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def audit(tmp_path, clock):
    return AuditLog(tmp_path / "audit.jsonl", clock=clock, fsync=False)


@pytest.fixture
def stack(clock, store, audit):
    """presence (4 h window, operator already checked in), breaker (threshold 500), gate (100 / 250)."""
    presence = Presence(store, timedelta(hours=4), clock=clock, audit=audit)
    breaker = CircuitBreaker(store, 500, timedelta(days=7), clock=clock, audit=audit)
    gate = Gate(presence, breaker, max_single=100, max_daily=250, audit=audit)
    presence.checkin("op-1")
    return SimpleNamespace(clock=clock, store=store, audit=audit, presence=presence, breaker=breaker, gate=gate)
