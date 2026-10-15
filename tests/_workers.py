"""Functions run in separate OS processes by the concurrency tests (spawned, so they import cleanly)."""

import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deadman_breaker import AuditLog, CircuitBreaker, Gate, JsonFileStore, Presence  # noqa: E402


def append_many(path: str, tag: str, count: int) -> None:
    log = AuditLog(path, fsync=False)
    for i in range(count):
        log.append("tick", tag=tag, i=i, pad="x" * 300)


def bump_counter(path: str, count: int) -> None:
    store = JsonFileStore(path, fsync=False)
    for _ in range(count):
        store.mutate(lambda doc: doc.update(n=doc.get("n", 0) + 1))


def spam_checks(path: str, count: int, marker: str) -> None:
    """Ask the gate for 10, ``count`` times; leave a marker file per allowed decision."""
    store = JsonFileStore(path, fsync=False)
    presence = Presence(store, timedelta(hours=1))
    breaker = CircuitBreaker(store, 100_000)
    gate = Gate(presence, breaker, max_single=100, max_daily=250)
    presence.checkin("worker")
    allowed = 0
    for _ in range(count):
        if gate.check(10, "load").allowed:
            allowed += 1
    Path(marker).write_text(str(allowed), encoding="ascii")
