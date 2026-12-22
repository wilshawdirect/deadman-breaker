# deadman-breaker

A small Python library that stops a program spending money unless a person is around and has approved it.
It has a check-in timer (`Presence`), a loss breaker that stays tripped until a two-step human reset (`CircuitBreaker`), a spend gate (`Gate`) and a hash-chained audit log (`AuditLog`). Standard library only.

## Quickstart

```python
from datetime import timedelta
from deadman_breaker import AuditLog, CircuitBreaker, Gate, JsonFileStore, Presence

store = JsonFileStore("guard.json")
audit = AuditLog("guard.audit.jsonl")
presence = Presence(store, window=timedelta(hours=4), audit=audit)
breaker = CircuitBreaker(store, threshold=500, window=timedelta(days=7), audit=audit)
gate = Gate(presence, breaker, max_single=100, max_daily=250, audit=audit)

presence.checkin("operator-1")  # a person says they are here

decision = gate.check(80, "renew licence", requester="agent-7")
if decision.allowed:
    gate.approve(decision.id, "operator-1")  # normally done in the operator's own process
    gate.spend(decision.id)                  # refused unless approved
    breaker.record(-12.5)                    # later: report what the spend actually lost
else:
    print("denied:", decision.reason.value)

too_big = gate.check(150, "new server", requester="agent-7")
print("150:", too_big.allowed, too_big.reason.value)
print(gate.usage())
print(audit.verify())
```

Output:

```text
150: False single_limit
Usage(spent=Decimal('80'), reserved=Decimal('0'), limit=Decimal('250'))
VerifyReport(ok=True, records=6, problems=(), last_seq=6, last_hash='5418a053b26c9d965020e2a0bd2ce75abb46f873cf9543a7caba6f716c6f9514', error=None)
```

The 80 went through because `presence.checkin` was recent and `gate.approve` was called before `gate.spend`. The 150 is over `max_single`, so `check` returns a denial with the reason code `single_limit`. If the net loss recorded with `breaker.record` over the last 7 days reaches 500, the breaker trips and stays tripped until `request_reset` and `confirm_reset` (a one-time code, optionally from a second person).

There is also a command line, `python -m deadman_breaker --store guard.json status`, which exits 0 only when everything is clear (`deadman_breaker/cli.py`). Two longer walkthroughs with a fake clock are in `examples/`.

## Install

Needs Python 3.11 or newer. No dependencies. Version 0.1.0 (alpha), not on PyPI.

```bash
pip install git+https://github.com/wilshawdirect/deadman-breaker
# or from a clone, with pytest and ruff:
pip install -e ".[dev]"
python -m pytest -q
```

## What's missing

- State is a JSON file or an in-memory dict (`JsonFileStore`, `MemoryStore`). For a database you write your own `Store` (two methods, `read` and `mutate`).
- The file lock (`deadman_breaker/_lock.py`) is advisory, may not work on network drives, and on a platform with neither `fcntl` nor `msvcrt` it only protects a single process.
- It never moves money and does not authenticate anyone: names like `operator-1` are plain strings, so a program that can edit the files or call `approve` itself is not stopped.
- The audit log shows tampering only if you keep an outside copy of `last_seq` and `last_hash`. Without one, a cut-off tail or a deleted file looks like a valid log.
- Time is wall-clock only. A bad clock locks the guards (`clock_skew`) rather than being corrected.

## License

MIT. Copyright 2026 Wilshaw.
