# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/) (0.x: the API may still change).

## [0.1.0] - 2026-10-15

First release.

### Pre-publication hardening (behaviour changes after an adversarial review)

Version stays 0.1.0 (never published). These changed what the code does:

- **A failed audit write no longer rolls back a trip.** `record()` saves the outcome and the trip first, then writes
  the audit lines. If the log is down the trip stands, `trip_unlogged` is set, `allowed()` keeps saying no, the trip
  line is retried by the next call (and written before a reset), and `record()` raises `AuditError` after saving.
- **A reset no longer destroys evidence.** Outcomes carry a never-reused `seq`; a confirmed reset stores
  `reset_after_seq` and the outcomes up to it stay in the store but stop counting. The baseline is a sequence number,
  so a back-dated outcome cannot slip under it. Stores written without `seq` still read. Every `record()` is logged
  as an `outcome` audit event.
- **The gate re-checks presence and the breaker inside its own lock** when they share its store, so a trip cannot slip
  in between the answer and the permission. Separate stores are asked just before the lock.
- **Clock high-water mark.** Pruning records the time it pruned at (the `clock` section). A clock that reads earlier
  by more than `clock_allowance` (5 minutes, configurable) stops pruning and is denied: breaker `clock_skew`,
  `Gate.check` denies and `spend` refuses with the new reason code `clock_skew`. Stops "jump forward, prune, set back".
- **A present-but-null section is corruption** (`StoreError`), not "fresh". `JsonFileStore(path, create=False)` makes a
  missing file fail closed too; `initialize()` creates it once, deliberately (CLI: `--no-create`, `init`).
- **Audit records carry their own hash** (`hash`), so an edit of the last record is detected. `verify(expect_seq=,
  expect_hash=)` checks an outside anchor (cut-off tail, deleted file, recomputed last record) and the report now
  returns `last_seq`, `last_hash` and `error`. The README states exactly what is and is not detected.
- The store `schema` must be exactly the integer `1` (`true` and `1.0` are refused).
- CLI: an overflowing `--window` / `--breaker-window` exits 2 with a message (durations are capped at 100 years, as
  are the library windows); `audit --verify` on an unreadable log exits 3; `audit --verify` prints the anchor.
- Amount arithmetic that could round (sums and negation through the default 28-digit context) is exact.

### Added

- `Presence`: operator-presence dead-man switch. `checkin()`, `is_present()`, `status()`, `require_presence()`.
  Inclusive window edge, a distrusted future-dated check-in (`clock_skew`), fail closed on any store problem.
- `CircuitBreaker`: rolling-loss breaker. `record()`, `evaluate()`, `allowed()`, `require_allowed()`. Trips when the
  rolling net loss reaches the threshold; latches; survives restarts and other processes; exact decimal arithmetic.
- Two-step human reset: `request_reset()` returns a one-time code (stored only as a salted hash, expiring, single use,
  attempt-limited, optional two-person rule); `confirm_reset()` closes the breaker and baselines the window (outcomes are kept).
- `Gate`: approve-before-spend. `check()` returns a typed `Decision` (ALLOW or DENY with reason codes
  `operator_absent`, `breaker_tripped`, `single_limit`, `daily_limit`, `store_error`); `approve()`, `spend()` (re-checks
  presence, breaker and limits), `release()`, `get()`, `usage()`. Reservations count against a rolling daily limit,
  atomically across processes.
- `AuditLog`: append-only JSONL with a cross-process file lock and a SHA-256 hash chain (`seq`, `prev`); `read()` and
  `verify()`. A permission that cannot be logged is not granted.
- `JsonFileStore` (atomic replace, fsync, cross-process lock, strict schema checks) and `MemoryStore`; a two-method
  `Store` protocol for custom backends. Pluggable clock (`ManualClock` for tests and replays).
- Command line: `python -m deadman_breaker status|checkin|reset-request|reset-confirm|audit`, with exit codes that work
  in shell conditions (`3` = failed closed).
- Examples, a README-driven test, CI on Linux and Windows for Python 3.11 and 3.12.
