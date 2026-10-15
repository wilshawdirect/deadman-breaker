"""The circuit breaker latches: gains and time do not close it, only a two-step human reset does.

Runs offline with an in-memory store and a manual clock.

    python examples/breaker_latch.py
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run from a checkout without installing

from deadman_breaker import CircuitBreaker, ManualClock, MemoryStore, ResetError  # noqa: E402


def main() -> int:
    clock = ManualClock()
    breaker = CircuitBreaker(
        MemoryStore(), threshold=500, window=timedelta(days=7), clock=clock, require_distinct_people=True
    )

    print("1. losses accumulate")
    for loss in (-300, -150):
        status = breaker.record(loss)
        print(f"  recorded {loss}: {status.state.value}, rolling loss {status.loss} of {status.threshold}")
    status = breaker.record(-50)
    print(f"  recorded -50: {status.state.value} (the limit is reached, not exceeded)")

    print("2. it stays tripped")
    breaker.record(1000)
    print(f"  after a gain of 1000: allowed={bool(breaker.allowed())}")
    clock.advance(timedelta(days=30))
    print(f"  30 days later:        allowed={bool(breaker.allowed())}  ({breaker.allowed().code.value})")

    print("3. two-step human reset")
    request = breaker.request_reset("operator-a")
    print("  operator-a requested a reset and received a one-time code")
    for who, code in (("operator-a", request.code), ("operator-b", "WRONG-CODE")):
        try:
            breaker.confirm_reset(who, code)
        except ResetError as exc:
            print(f"  {who} confirming: refused ({exc.reason.value})")
    breaker.confirm_reset("operator-b", request.code)
    print(f"  operator-b confirmed with the right code: allowed={bool(breaker.allowed())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
