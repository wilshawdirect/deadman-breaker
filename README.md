# deadman-breaker

Guardrails for autonomous programs that can spend money or take irreversible actions. Three small, composable
pieces, **Python 3.11+, standard library only, no network**:

1. **Operator-presence dead-man switch.** A human must check in within a window, or the guard closes.
2. **Rolling-loss circuit breaker.** Record realised outcomes; when the rolling net loss reaches a limit it trips,
   *stays tripped*, and only a **two-step human reset** with a one-time code closes it.
3. **Approve-before-spend gate.** Limits, typed ALLOW / DENY decisions with reason codes, a human approval step,
   and an **append-only, hash-chained audit log** of every check, approval, spend and refusal.

```
agent --check(amount, purpose)--> [ presence ] [ breaker ] [ single limit ] [ daily limit ]
                                         |
                       ALLOW (a reservation)  or  DENY(reason_code)
                                         |
              human --approve(id)-->  approved --spend(id)--> permission slip (re-checks everything)
                                         |
                       every step appended to  audit.jsonl  (seq, hash of the previous line, own hash)
```

Everything fails **closed**: an unreadable or corrupt store, a failed audit write, a clock that looks wrong all mean
"no", never "yes".

> **Read [Limits and non-goals](#limits-and-non-goals) before relying on it.** It is a seat belt for a cooperative
> program, not access control, and it moves no money.

## Why

Agents that act on their own tend to fail in three boring ways: they keep going after the human stopped watching,
they keep losing money after the first signs that something is wrong, and they take one big action nobody looked at.
This library puts one small, testable guard in front of each:

| failure | guard |
|---|---|
| the operator walked away, the agent carries on | `Presence`: no fresh check-in, no action |
| a run of losses is treated as noise | `CircuitBreaker`: trips at a limit, latches, needs a human |
| one large or unreviewed action | `Gate`: per-action and per-day limits, a human approval per decision |
| "what did it actually do, and who allowed it?" | `AuditLog`: append-only JSONL, hash-chained |
| the guard's own state is damaged | every component fails closed and says why |

## Install

Not on PyPI yet. From a checkout:

```bash
pip install .                 # or: pip install -e ".[dev]" for the tests and the linter
```

There are no runtime dependencies. You can also run `python -m deadman_breaker` from the repository root.

## Quickstart

```python
from datetime import timedelta
from deadman_breaker import AuditLog, CircuitBreaker, Gate, JsonFileStore, Presence

store = JsonFileStore("guard.json")                      # one JSON file shared by all three pieces
audit = AuditLog("guard.audit.jsonl")                    # append-only, hash-chained
presence = Presence(store, window=timedelta(hours=4), audit=audit)
breaker = CircuitBreaker(store, threshold=500, window=timedelta(days=7), audit=audit)
gate = Gate(presence, breaker, max_single=100, max_daily=250, audit=audit)

presence.checkin("operator-1")                           # a human says "I am here"

decision = gate.check(80, "renew licence", requester="agent-7")    # ALLOW, or DENY with a reason code
if decision.allowed:
    gate.approve(decision.id, "operator-1")              # a human signs off (in the operator's own process)
    gate.spend(decision.id)                              # refused unless approved; re-checks everything
    breaker.record(-12.5)                                # later: report a realised outcome (loss)
else:
    print("denied:", decision.reason.value)              # operator_absent, breaker_tripped, single_limit, ...

print(audit.verify())                                    # VerifyReport(ok=True, records=..., problems=())
```

Two runnable walkthroughs with a manual clock live in [`examples/`](examples):
`python examples/agent_budget.py` and `python examples/breaker_latch.py`.

## The three pieces

### Presence (dead-man switch)

```python
presence = Presence(store, window=timedelta(hours=4))
presence.checkin("operator-1")
presence.is_present()          # True / False
presence.status()              # PresenceStatus: present, code, detail, age, last_checkin, ...
presence.require_presence()    # returns the status, or raises OperatorAbsentError
```

* Present means the last check-in is **at most** `window` old. The edge is inclusive: exactly `window` still counts,
  one microsecond more does not.
* Absent, with a code saying why: `never_checked_in`, `expired`, `clock_skew` (the stored check-in is dated more
  than `max_clock_skew`, 60 s by default, in the future), `store_error`.

### Circuit breaker (rolling loss, latching)

```python
breaker = CircuitBreaker(store, threshold=500, window=timedelta(days=7))
breaker.record(-120)                     # positive = gain, negative = loss; trips at once if the limit is reached
breaker.record(40, at=some_aware_datetime)
breaker.allowed()                        # Verdict: truthy when closed; falsy with .code and .detail otherwise
breaker.evaluate()                       # trip now if the rolling loss has reached the limit (record() already does)
```

* **Trips when the rolling net loss reaches the threshold.** A threshold of 500 means a net loss of 500 trips it and
  499.99 does not. The net is the sum of outcomes in the last `window` (an outcome exactly `window` old still counts);
  gains offset losses inside the window. Amounts are exact decimals (`0.1 + 0.2 == 0.3`), never binary floats.
* **Latching.** Once tripped it stays tripped. Later gains, the losses ageing out of the window, a restart or a new
  process reading the store all leave it tripped. Nothing in the library resets it by itself, ever.
* **Two-step human reset.**

  ```python
  request = breaker.request_reset("operator-a")        # step 1: returns a one-time code
  breaker.confirm_reset("operator-b", request.code)    # step 2: closes the breaker
  ```

  Only a salted hash of the code is stored. The code expires after `reset_ttl` (15 minutes), is single use, and a
  wrong code is refused and counted; after `max_reset_attempts` (3) wrong codes the request is voided. A new request
  invalidates the previous code. With `require_distinct_people=True` the confirmer must be a different person from
  the requester (identities are labels you pass in, compared case-insensitively). Deliver the code to the
  confirming human over a channel the guarded program cannot read.

  **A reset keeps the evidence.** Every recorded outcome has a sequence number (`seq`, never reused). A confirmed
  reset stores a baseline, `reset_after_seq`: outcomes up to it stay in the state file but no longer count, so the
  breaker does not re-trip on the same losses. Anything recorded afterwards counts, whatever timestamp it carries
  (the baseline is a sequence number, not a time, so a back-dated `record(at=...)` cannot slip under it).
* **Persist first, log second.** `record()` saves the outcome and the trip it causes, then writes the audit lines
  (`outcome`, and `trip` if it tripped). If the audit write fails, the state is **not** rolled back: the outcome
  is kept, the trip stands, `trip_unlogged` is set in the state, `allowed()` keeps saying no (its detail says the trip
  is not yet in the log), `record()` raises `AuditError`, and the next `allowed()` / `evaluate()` / `record()` retries
  the trip line. A reset writes a pending trip line before it closes the breaker.
* **Clock policy.** Whenever the breaker prunes aged-out outcomes it stores the time it did so (the `clock` section).
  A clock that later reads earlier than that by more than `clock_allowance` (5 minutes) is not trusted: no pruning,
  `allowed()` says no with code `clock_skew` (a tripped breaker still says `tripped`), outcomes are still recorded.
  This stops "jump the clock forward so the history is pruned, then set it back". A genuinely wrong forward jump
  locks the guard until the clock catches up, or until the operator has checked the clock and deleted the `clock`
  section from the state file.

### Gate (approve before spend)

```python
gate = Gate(presence, breaker, max_single=100, max_daily=250)
decision = gate.check(80, "purpose text")      # typed Decision
gate.approve(decision.id, "operator-1")        # a human marks an ALLOW as approved
gate.spend(decision.id)                        # raises SpendRefusedError unless approved and still safe
gate.release(decision.id, "operator-1")        # give back an unspent reservation
gate.usage()                                   # spent / reserved / remaining over the rolling day
```

`check` asks in this order and returns the first failure as the reason code:

| reason | meaning |
|---|---|
| `store_error` | presence, breaker, gate state or the audit log could not be read or written |
| `clock_skew` | the clock reads earlier than the latest time recorded in the store (beyond `clock_allowance`), or the stored check-in is dated in the future |
| `operator_absent` | no fresh check-in |
| `breaker_tripped` | the circuit breaker is tripped |
| `single_limit` | the amount is above `max_single` (equal passes) |
| `daily_limit` | the amount does not fit in what is left of `max_daily` over the rolling `daily_window` (24 h) |

* An ALLOW **reserves** its amount straight away, so many checks cannot jointly overshoot the daily limit (the
  accounting is atomic across processes). A reservation becomes spent on `spend`, and an unspent one frees itself
  after `decision_ttl` (1 hour) or on `release`. Denied checks reserve nothing (the state file keeps only the latest
  100 denials for lookup; the audit log has them all).
* `spend` is the permission slip. It refuses anything that is not allowed, approved, unexpired and unspent, and it
  **asks presence, the breaker, the clock and the limits again**, because the world may have changed since the check.
  It returns the decision on success; you then perform the action. Each decision can be spent once.
* **Same lock, same document.** When `presence` and `breaker` use the very same store object as the gate (the default
  when you build all three on one store), `check` and `spend` read their answers from the document the gate has
  locked, so a trip or an operator leaving cannot slip in between the answer and the action. If they use a different
  store, they are asked just before the gate's lock is taken.
* **Time.** The gate stores the latest time it has seen and prunes old decisions only with a clock that is not behind
  it (`clock_allowance`, 5 minutes by default); behind it, `check` denies and `spend` refuses with `clock_skew`.
* `approve` refuses denied, unknown, expired, spent, released or already approved decisions, and (by default) an
  approval by the same identity that was named as `requester`.
* Malformed requests (a non-positive amount, an empty purpose) raise `ValueError`; they are bugs, not decisions.
* Refusals raise `ApprovalError` / `SpendRefusedError` / `GateError`, each with a machine-readable `.reason`.

### Audit log

```python
audit = AuditLog("guard.audit.jsonl")
audit.append("custom_event", detail="anything JSON-able")
for record in audit.read(): ...
audit.verify()                  # VerifyReport(ok, records, problems, last_seq, last_hash, error)
audit.verify(expect_seq=812, expect_hash="...")   # also check an anchor you saved earlier
```

One JSON object per line, ASCII only. Every record has `seq` (1, 2, 3 ...), `ts`, `event`, `prev` (the SHA-256 of the
previous line) and `hash` (the SHA-256 of the record's own canonical content, `prev` included). Appends take a
cross-process file lock, so several processes can write to one log without interleaving or losing lines. A torn last
line (a crash mid-write) is kept as its own line; the next record starts cleanly after it.

What `verify()` does and does not detect:

| change to the file | without an anchor | with `expect_seq` / `expect_hash` |
|---|---|---|
| a record edited (the last one included), hash not recomputed | detected | detected |
| a record deleted, inserted or reordered in the middle | detected | detected |
| the last record edited **and its own hash recomputed** | not detected | detected |
| records cut off the end | not detected | detected |
| the whole file deleted or emptied | not detected (it reads as an empty log) | detected |
| the whole file rewritten, every hash recomputed | not detected | detected only if the anchored record changed |

An anchor is just the `seq` and `hash` of a recent record (`verify()` returns them as `last_seq` / `last_hash`, and
`audit --verify` prints them). Keep it somewhere the guarded program cannot write. The log is tamper-evident, not
tamper-proof.

**A permission that cannot be logged is not granted.** When an audit log is configured and cannot be written, `check`
denies with `store_error`, `spend` refuses, and the state change is rolled back. Refusals and denials still stand if
their own log line cannot be written. The one exception to "roll back" is the breaker: a trip is never undone because
its log line failed (see above).

## Fail-closed semantics

| situation | result |
|---|---|
| store file missing, `JsonFileStore(path)` (the default, `create=True`) | a fresh empty state (first run): presence says `never_checked_in`, the breaker is closed. **A deleted file forgets a tripped breaker.** |
| store file missing, `JsonFileStore(path, create=False)` | `StoreError`: fails closed. Create the file once, deliberately, with `store.initialize()` (CLI: `init`). Use this in production. |
| store file unreadable, empty, invalid JSON, `schema` not exactly the integer `1` (`true` and `1.0` are refused), or any section the wrong shape | `StoreError`; `is_present()` is `False`, `allowed()` is falsy with `store_error`, `Gate.check` denies with `store_error` |
| a section that is present but `null` (`"breaker": null`, `"presence": null`, `"gate": null`, `"clock": null`) | the same `StoreError`: only an *absent* section means "fresh"; a null one is corruption |
| lock cannot be taken within the timeout, or the write fails | `StoreError`, nothing is changed |
| audit log unwritable | `AuditError` (a `StoreError`); the guarded operation does not happen |
| stored check-in dated in the future beyond the skew allowance | absent (`clock_skew`) |
| clock reads earlier than the latest time any guard recorded, beyond `clock_allowance` | `clock_skew`: breaker `allowed()` is falsy, `Gate.check` denies, `spend` refuses (see the breaker's clock policy) |
| a clock returning a naive datetime | `ValueError`: refused rather than guessed |

A damaged store file is never overwritten by a failed attempt to use it.

## Command line

```bash
python -m deadman_breaker --store guard.json status                 # exit 0 only if clear
python -m deadman_breaker --store guard.json checkin --by operator-1
python -m deadman_breaker --store guard.json reset-request --by operator-a
python -m deadman_breaker --store guard.json reset-confirm --by operator-b --code ABCD-EFGH
python -m deadman_breaker --store guard.json audit --tail 20        # or: audit --verify
python -m deadman_breaker --store guard.json init                   # create the state file (for --no-create)
```

Options: `--store` (env `DEADMAN_STORE`, default `deadman.json`), `--audit` (default: the store's name with `.audit.jsonl`, so `guard.json` logs to `guard.audit.jsonl`),
`--window` (check-in window, default `1h`), `--threshold` (without it `status` shows the latched state but evaluates
nothing), `--breaker-window` (default `7d`), `--distinct-people`, `--no-create` (a missing state file fails closed
instead of starting fresh; run `init` once). Durations look like `30s`, `15m`, `4h`, `7d`, `1h30m` (at most 100 years).
`audit --verify` prints the anchor of the log and takes `--expect-seq N --expect-hash H` to check one.
Exit codes: `0` clear or done, `1` not clear or refused, `2` usage error, `3` store failure (failed closed). Handy in
a wrapper: `python -m deadman_breaker status && ./run-the-agent`.

## Limits and non-goals

* **It is not a payment system.** `spend()` records a permission and returns; the library never moves money, calls
  an API or talks to the network. Your code acts only if `spend()` returned.
* **It is not access control.** It guards a *cooperative* program from its own mistakes. A program that can call
  `gate.approve`, edit the store file, delete the audit log or skip the gate entirely is not stopped by anything
  here. Give the guarded program a handle that can only `check` and `spend`; run `approve`, `checkin` and the reset
  steps in an operator-controlled process; keep the state files writable only by that operator account; and enforce
  real limits where the money actually lives (the payment provider, the cloud budget, the credential's scope).
* **Identities are labels.** `approver`, `requester` and `by` are strings you supply. Nothing authenticates them.
  The two-person rule and the self-approval check compare labels.
* **Deleting the store resets the breaker** and the presence record; the latch lives in the file. Protect the file,
  and use `JsonFileStore(path, create=False)` so that a missing file is an error instead of a fresh start. (Editing
  the file to say `"state": "closed"` is the same attack and nothing here can stop it: see "not access control".)
* **The audit chain is tamper-evident, not tamper-proof.** See the table above: without an outside anchor, cut-off
  records, a deleted file and a rewritten last record all read as a valid log.
* **Locks are advisory** and may not work on some network file systems. Use a local disk, or write your own `Store`.
* **Clocks.** Everything depends on the clock you give it. Windows are measured with wall-clock time. The guards
  remember the latest time they pruned at and distrust a clock that falls behind it (`clock_skew`), which stops the
  forward-jump-then-back trick, but history pruned during a forward jump stays pruned, and an attacker who can set the
  clock *and* edit the state file is out of scope. A forward jump that was a mistake locks the guards until the clock
  catches up or the operator clears the `clock` section after checking the clock.
* **It only knows what it is told.** The breaker sees the outcomes you `record` (with the timestamps you give); a loss
  that is never reported, or is backdated past the window, never trips it. The gate trusts the `amount` and `purpose`
  you pass to `check`, and does not verify that the action you then take matches the approved decision.
* **Limits are policy.** The thresholds are numbers you choose; nothing here knows what a sensible loss is.
* **Currency-neutral.** Amounts are plain exact decimals (up to 18 decimal places, below `1e18`).
* The state file holds the breaker's outcomes and the gate's decisions; the audit log holds purposes you pass in.
  Do not put secrets in either.

## Bring your own store

A `Store` is two methods, `read() -> dict` and `mutate(fn)` (run `fn(doc)` on the freshest document under an exclusive
lock, save atomically, save nothing if `fn` raises). Implement them over a database row or a lock service if a local
file does not fit, and raise `StoreError` for anything that goes wrong. `MemoryStore` is the in-process reference
implementation used by the tests.

## Development

```bash
pip install -e ".[dev]"
python -W error -m pytest -q      # warnings are errors
ruff check . && ruff format --check .
```

CI runs the linter, the format check and the tests on Python 3.11 and 3.12, on Linux and Windows. See
[CHANGELOG.md](CHANGELOG.md).

## License

MIT. Copyright (c) 2026 ADZ.
