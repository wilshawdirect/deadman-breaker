"""A guarded agent: it asks the gate for permission, a human approves, the guards keep it honest.

Runs offline in a temporary directory with a manual clock, so every run prints the same thing.

    python examples/agent_budget.py
"""

from __future__ import annotations

import sys
import tempfile
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run from a checkout without installing

from deadman_breaker import (  # noqa: E402
    AuditLog,
    CircuitBreaker,
    Gate,
    JsonFileStore,
    ManualClock,
    Presence,
    SpendRefusedError,
)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        clock = ManualClock()
        store = JsonFileStore(Path(tmp) / "guard.json")
        audit = AuditLog(Path(tmp) / "guard.audit.jsonl", clock=clock)
        presence = Presence(store, timedelta(hours=4), clock=clock, audit=audit)
        breaker = CircuitBreaker(store, 500, timedelta(days=7), clock=clock, audit=audit)
        gate = Gate(presence, breaker, max_single=100, max_daily=250, audit=audit)

        def ask(amount: int, purpose: str) -> str:
            decision = gate.check(amount, purpose, requester="agent-7")
            verdict = "ALLOW" if decision.allowed else f"DENY ({decision.reason})"
            print(f"  ask {amount:>3} for {purpose!r}: {verdict}")
            return decision.id

        print("1. nobody has checked in yet")
        ask(40, "restock")

        print("2. the operator checks in; the agent asks for 80")
        presence.checkin("operator-1")
        decision_id = ask(80, "monthly licence")
        try:
            gate.spend(decision_id)
        except SpendRefusedError as exc:
            print(f"  spend before approval: refused ({exc.reason.value})")
        gate.approve(decision_id, "operator-1")
        gate.spend(decision_id)
        print("  approved by operator-1, then spent")

        print("3. limits")
        ask(150, "one big thing")  # single_limit
        second = ask(90, "second purchase")
        gate.approve(second, "operator-1")
        gate.spend(second)
        ask(90, "third purchase")  # 80 + 90 + 90 > 250: daily_limit

        print("4. five hours later the operator has not checked in again")
        clock.advance(timedelta(hours=5))
        ask(10, "anything")  # operator_absent

        report = audit.verify()
        print(f"audit log: {report.records} records, chain {'intact' if report.ok else 'BROKEN'}")
        return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
