"""Regression tests for the pre-publication review findings (one section per finding)."""

import hashlib
import json
from datetime import timedelta

import pytest
from helpers import stamp

from deadman_breaker import (
    AuditError,
    AuditLog,
    BreakerCode,
    BreakerState,
    CircuitBreaker,
    Gate,
    JsonFileStore,
    ManualClock,
    MemoryStore,
    Presence,
    PresenceCode,
    Reason,
    SpendRefusedError,
    StoreError,
)
from deadman_breaker.cli import main

WEEK = timedelta(days=7)
MICRO = timedelta(microseconds=1)
ALLOWANCE = timedelta(minutes=5)


class FlakyLog(AuditLog):
    """An audit log that can be switched off."""

    broken = False

    def append(self, event, /, **fields):
        if self.broken:
            raise AuditError("the audit log is down")
        return super().append(event, **fields)


@pytest.fixture
def flaky(tmp_path, clock):
    return FlakyLog(tmp_path / "audit.jsonl", clock=clock, fsync=False)


def events_of(log):
    return [r["event"] for r in log.read()]


# -- 1. a failed audit write must not roll back a trip ---------------------------------------------------------


def test_a_failed_audit_write_does_not_roll_back_the_trip(clock, store, flaky):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=flaky)
    breaker.record(-10)
    flaky.broken = True
    with pytest.raises(AuditError):
        breaker.record(-150)
    status = breaker.status()
    assert status.state is BreakerState.TRIPPED and status.net == -160 and status.trip_logged is False
    verdict = breaker.allowed()
    assert not verdict and verdict.code is BreakerCode.TRIPPED
    assert "not yet in the audit log" in verdict.detail
    assert store.read()["breaker"]["trip_unlogged"] is True
    assert not breaker.allowed()  # still denied, and still pending, while the log stays down


def test_the_unlogged_trip_line_is_retried_when_the_log_recovers(clock, store, flaky):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=flaky)
    flaky.broken = True
    with pytest.raises(AuditError):
        breaker.record(-150)
    flaky.broken = False
    verdict = breaker.allowed()  # the next call retries the trip line
    assert not verdict and verdict.code is BreakerCode.TRIPPED
    assert breaker.status().trip_logged is True and store.read()["breaker"]["trip_unlogged"] is False
    breaker.allowed()
    breaker.evaluate()
    assert events_of(flaky).count("trip") == 1  # written once, not on every call
    trip = next(r for r in flaky.read() if r["event"] == "trip")
    assert trip["loss"] == "150" and "tripped_at" in trip
    assert flaky.verify().ok


def test_the_unlogged_trip_survives_an_unwritable_log_path_on_disk(tmp_path, clock):
    log_path = tmp_path / "audit.jsonl"
    breaker = CircuitBreaker(JsonFileStore(tmp_path / "state.json"), 100, WEEK, clock=clock, audit=AuditLog(log_path))
    breaker.record(-10)
    log_path.rename(tmp_path / "saved.jsonl")
    log_path.mkdir()  # a directory where the log file should be
    with pytest.raises(AuditError):
        breaker.record(-150)
    assert not breaker.allowed()
    log_path.rmdir()
    (tmp_path / "saved.jsonl").rename(log_path)
    assert not breaker.allowed()
    assert breaker.status().trip_logged is True and "trip" in events_of(AuditLog(log_path))


def test_a_trip_found_by_evaluate_stands_through_an_audit_outage(clock, store, flaky):
    store.mutate(
        lambda doc: doc.update(
            breaker={
                "state": "closed",
                "events": [{"at": stamp(clock()), "amount": "-500"}],
                "resets": 0,
                "last_reset": None,
                "pending_reset": None,
            }
        )
    )
    flaky.broken = True
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=flaky)
    status = breaker.evaluate()  # does not raise: the trip must stand
    assert status.state is BreakerState.TRIPPED and status.trip_logged is False
    assert not breaker.allowed()


def test_an_outcome_is_kept_even_if_only_its_audit_line_fails(clock, store, flaky):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=flaky)
    flaky.broken = True
    with pytest.raises(AuditError):
        breaker.record(-30)
    assert breaker.status().net == -30
    assert breaker.status().state is BreakerState.CLOSED


def test_the_gate_keeps_denying_while_a_trip_is_unlogged(clock, store, flaky):
    presence = Presence(store, timedelta(hours=4), clock=clock)
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=flaky)
    gate = Gate(presence, breaker, 100, 250)
    presence.checkin()
    flaky.broken = True
    with pytest.raises(AuditError):
        breaker.record(-150)
    assert gate.check(10, "x").reason is Reason.BREAKER_TRIPPED


def test_a_pending_trip_line_is_written_before_the_reset_closes_it(clock, store, flaky):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=flaky)
    flaky.broken = True
    with pytest.raises(AuditError):
        breaker.record(-100)
    flaky.broken = False
    breaker.confirm_reset("op-b", breaker.request_reset("op-a").code)
    events = events_of(flaky)
    assert events.count("trip") == 1 and events.index("trip") < events.index("reset_confirmed")
    assert breaker.allowed() and store.read()["breaker"]["trip_unlogged"] is False


# -- 2. a reset keeps the evidence and baselines by sequence number --------------------------------------------


def test_a_reset_keeps_every_outcome_as_evidence(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-60)
    breaker.record(-40)
    breaker.confirm_reset("op-b", breaker.request_reset("op-a").code)
    section = store.read()["breaker"]
    assert [e["amount"] for e in section["events"]] == ["-60", "-40"]
    assert breaker.status().net == 0 and breaker.allowed()


def test_outcomes_get_rising_sequence_numbers_and_the_reset_stores_a_baseline(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    for amount in (-1, -2, -100):
        breaker.record(amount)
    assert [e["seq"] for e in store.read()["breaker"]["events"]] == [1, 2, 3]
    breaker.confirm_reset("op-b", breaker.request_reset("op-a").code)
    section = store.read()["breaker"]
    assert section["reset_after_seq"] == 3 and section["last_seq"] == 3
    breaker.record(-5)
    assert store.read()["breaker"]["events"][-1]["seq"] == 4
    assert breaker.status().net == -5


def test_a_back_dated_outcome_recorded_after_a_reset_still_counts(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-100)
    clock.advance(timedelta(hours=1))
    breaker.confirm_reset("op-b", breaker.request_reset("op-a").code)
    status = breaker.record(-100, at=clock() - timedelta(days=2))  # dated before the reset, reported after it
    assert status.state is BreakerState.TRIPPED


def test_the_baseline_survives_every_outcome_ageing_out(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-100)
    breaker.confirm_reset("op-b", breaker.request_reset("op-a").code)
    clock.advance(timedelta(days=8))  # the old outcome is pruned; the sequence must not restart below the baseline
    assert breaker.record(-100).state is BreakerState.TRIPPED


def test_every_record_is_an_outcome_audit_event(clock, store, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl", clock=clock, fsync=False)
    breaker = CircuitBreaker(store, 1000, WEEK, clock=clock, audit=audit)
    breaker.record(5, note="refund")
    breaker.record(-3, at=clock() - timedelta(hours=1))
    first, second = list(audit.read())
    assert first["event"] == "outcome" and first["amount"] == "5" and first["note"] == "refund"
    assert first["outcome_seq"] == 1 and second["outcome_seq"] == 2
    assert second["at"] == "2029-12-31T23:00:00.000000+00:00"


LEGACY_EVENTS = [
    {"at": "2030-01-01T00:00:00+00:00", "amount": "-60"},
    {"at": "2030-01-01T00:00:00+00:00", "amount": "-30"},
]


def legacy_store(**extra):
    section = {"state": "closed", "events": LEGACY_EVENTS, "resets": 0, "last_reset": None, "pending_reset": None}
    return MemoryStore({"schema": 1, "breaker": {**section, **extra}})


def test_a_store_written_before_events_were_numbered_still_reads(clock):
    breaker = CircuitBreaker(legacy_store(), 100, WEEK, clock=clock)
    assert breaker.status().net == -90
    assert breaker.record(-10).state is BreakerState.TRIPPED


def test_a_legacy_store_resets_cleanly(clock):
    store = legacy_store()
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-10)  # trips
    breaker.confirm_reset("op-b", breaker.request_reset("op-a").code)
    assert breaker.allowed() and breaker.status().net == 0
    seqs = [e["seq"] for e in store.read()["breaker"]["events"]]
    assert seqs == [1, 2, 3] and store.read()["breaker"]["reset_after_seq"] == 3


# -- 3. the gate re-checks presence and the breaker under its own lock ------------------------------------------


class RacyStore(JsonFileStore):
    """Runs a hook (another process changing the state) just before the next mutation takes the lock."""

    hook = None

    def mutate(self, fn):
        hook, self.hook = self.hook, None
        if hook is not None:
            hook()
        return super().mutate(fn)


@pytest.fixture
def racy(tmp_path, clock):
    path = tmp_path / "state.json"
    store = RacyStore(path, fsync=False)
    presence = Presence(store, timedelta(hours=1), clock=clock)
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    gate = Gate(presence, breaker, 100, 100)
    presence.checkin("op")
    other = JsonFileStore(path, fsync=False)
    return store, gate, other


def test_a_trip_between_the_precheck_and_the_gate_lock_blocks_spend(racy, clock):
    store, gate, other = racy
    decision = gate.check(50, "t", requester="bot")
    gate.approve(decision.id, "op")
    store.hook = lambda: CircuitBreaker(other, 100, WEEK, clock=clock).record(-500)
    with pytest.raises(SpendRefusedError) as info:
        gate.spend(decision.id)
    assert info.value.reason is Reason.BREAKER_TRIPPED
    assert gate.get(decision.id).spent is False


def test_a_trip_between_the_precheck_and_the_gate_lock_denies_a_check(racy, clock):
    store, gate, other = racy
    store.hook = lambda: CircuitBreaker(other, 100, WEEK, clock=clock).record(-500)
    assert gate.check(10, "x").reason is Reason.BREAKER_TRIPPED


def test_the_operator_leaving_between_the_precheck_and_the_gate_lock_blocks_spend(racy, clock):
    store, gate, other = racy
    decision = gate.check(50, "t", requester="bot")
    gate.approve(decision.id, "op")
    stale = {"last_checkin": stamp(clock() - timedelta(hours=2)), "by": "op"}
    store.hook = lambda: other.mutate(lambda doc: doc.update(presence=stale))
    with pytest.raises(SpendRefusedError) as info:
        gate.spend(decision.id)
    assert info.value.reason is Reason.OPERATOR_ABSENT


def test_a_trip_settled_inside_the_gate_lock_is_saved_even_though_the_spend_is_refused(racy, clock):
    store, gate, other = racy
    decision = gate.check(50, "t", requester="bot")
    gate.approve(decision.id, "op")
    other.mutate(
        lambda doc: doc.update(
            breaker={
                "state": "closed",
                "events": [{"seq": 1, "at": stamp(clock()), "amount": "-500"}],
                "last_seq": 1,
                "resets": 0,
                "last_reset": None,
                "pending_reset": None,
            }
        )
    )
    with pytest.raises(SpendRefusedError):
        gate.spend(decision.id)
    assert other.read()["breaker"]["state"] == "tripped"  # the latch was persisted by the refused spend


# -- 4. a forward clock jump must not wipe history ---------------------------------------------------------------


def spend_amount(stack, amount):
    decision = stack.gate.check(amount, "x")
    assert decision.allowed, decision.detail
    stack.gate.approve(decision.id, "op-1")
    return stack.gate.spend(decision.id)


def test_a_forward_clock_jump_then_back_cannot_reuse_the_daily_budget(stack):
    spend_amount(stack, 100)
    spend_amount(stack, 100)
    stack.clock.advance(timedelta(days=3))
    stack.presence.checkin("op-1")
    assert stack.gate.check(1, "after the jump").allowed  # prunes the old spends, and records the time it did so
    stack.clock.advance(timedelta(days=-3))
    stack.presence.checkin("op-1")
    decision = stack.gate.check(100, "reuse")
    assert decision.reason is Reason.CLOCK_SKEW
    assert "earlier than the latest time" in decision.detail


def test_once_the_clock_catches_up_the_gate_works_again(stack):
    spend_amount(stack, 100)
    stack.clock.advance(timedelta(days=3))
    stack.presence.checkin("op-1")
    stack.gate.check(1, "mark the time")
    stack.clock.advance(timedelta(days=-3))
    stack.presence.checkin("op-1")
    assert stack.gate.check(10, "x").reason is Reason.CLOCK_SKEW
    stack.clock.advance(timedelta(days=3))
    stack.presence.checkin("op-1")
    assert stack.gate.check(10, "x").allowed


def test_an_operator_can_clear_the_mark_after_fixing_the_clock(stack):
    stack.clock.advance(timedelta(days=3))
    stack.presence.checkin("op-1")
    stack.gate.check(1, "mark the time")
    stack.clock.advance(timedelta(days=-3))
    stack.presence.checkin("op-1")
    assert stack.gate.check(10, "x").reason is Reason.CLOCK_SKEW
    stack.store.mutate(lambda doc: doc.pop("clock"))  # documented remedy, after checking the clock is right
    assert stack.gate.check(10, "x").allowed


def test_the_allowance_edge_for_the_gate(stack):
    stack.clock.advance(timedelta(hours=2))
    stack.presence.checkin("op-1")
    stack.gate.check(1, "mark")
    mark = stack.clock()
    stack.clock.set(mark - ALLOWANCE)
    stack.presence.checkin("op-1")
    assert stack.gate.check(1, "exactly at the allowance").allowed
    stack.clock.set(mark - ALLOWANCE - MICRO)
    stack.presence.checkin("op-1")
    assert stack.gate.check(1, "one microsecond past it").reason is Reason.CLOCK_SKEW


def test_spend_is_refused_when_the_clock_is_behind(stack):
    decision = stack.gate.check(10, "x")
    stack.gate.approve(decision.id, "op-1")
    stack.clock.advance(timedelta(minutes=30))
    stack.gate.check(1, "mark the time")
    stack.clock.advance(timedelta(minutes=-20))
    stack.presence.checkin("op-1")
    with pytest.raises(SpendRefusedError) as info:
        stack.gate.spend(decision.id)
    assert info.value.reason is Reason.CLOCK_SKEW


def test_the_breaker_denies_with_clock_skew_after_a_forward_jump_and_back(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-90)
    clock.advance(timedelta(days=30))
    breaker.record(0)  # prunes the old outcome and records the time it did so
    clock.advance(timedelta(days=-30))
    status = breaker.record(-20)  # still recorded, but nothing is pruned and the answer is not trusted
    assert status.clock_behind is True and status.state is BreakerState.CLOSED
    verdict = breaker.allowed()
    assert not verdict and verdict.code is BreakerCode.CLOCK_SKEW
    clock.advance(timedelta(days=30))
    assert breaker.allowed()


def test_a_tripped_breaker_reports_tripped_not_clock_skew(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    clock.advance(timedelta(days=30))
    breaker.record(-100)
    clock.advance(timedelta(days=-30))
    assert breaker.allowed().code is BreakerCode.TRIPPED


def test_pruning_records_the_time_it_pruned_at(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-1)
    assert store.read()["clock"] == {"max_seen": stamp(clock())}
    clock.advance(timedelta(days=1))
    breaker.record(-1)
    assert store.read()["clock"] == {"max_seen": stamp(clock())}
    clock.advance(timedelta(minutes=-1))  # a small step back is tolerated and does not lower the mark
    assert breaker.record(-1).clock_behind is False
    assert store.read()["clock"]["max_seen"] == stamp(clock() + timedelta(minutes=1))


def test_the_breaker_allowance_is_configurable(clock, store):
    strict = CircuitBreaker(store, 100, WEEK, clock=clock, clock_allowance=timedelta(0))
    strict.record(-1)
    clock.advance(-MICRO)
    assert strict.status().clock_behind is True
    with pytest.raises(ValueError):
        CircuitBreaker(store, 100, clock_allowance=timedelta(seconds=-1))
    with pytest.raises(ValueError):
        Gate(
            Presence(store, timedelta(hours=1)), CircuitBreaker(store, 100), 1, 1, clock_allowance=timedelta(seconds=-1)
        )


@pytest.mark.parametrize(
    "mark", [None, "now", 5, {"max_seen": 5}, {"max_seen": "never"}, {"max_seen": "2030-01-01T00:00:00"}]
)
def test_a_corrupt_clock_mark_fails_closed(stack, mark):
    stack.store.mutate(lambda doc: doc.update(clock=mark))
    assert stack.gate.check(10, "x").reason is Reason.STORE_ERROR
    assert stack.breaker.allowed().code is BreakerCode.STORE_ERROR
    with pytest.raises(StoreError):
        stack.breaker.record(-1)


def test_presence_still_distrusts_a_future_dated_checkin(stack):
    stack.clock.advance(timedelta(hours=1))
    stack.presence.checkin("op-1")
    stack.clock.advance(timedelta(hours=-1))
    assert stack.presence.status().code is PresenceCode.CLOCK_SKEW
    assert stack.gate.check(1, "x").reason is Reason.CLOCK_SKEW


# -- 5. null sections, and a store that must already exist ------------------------------------------------------


@pytest.mark.parametrize("key", ["presence", "breaker", "gate", "clock"])
def test_a_present_but_null_section_fails_closed_everywhere(stack, key):
    stack.store.mutate(lambda doc: doc.update({key: None}))
    assert stack.gate.check(10, "x").reason is Reason.STORE_ERROR
    if key == "presence":
        assert stack.presence.status().code is PresenceCode.STORE_ERROR
        assert not stack.presence.is_present()
    if key in ("breaker", "clock"):
        assert stack.breaker.allowed().code is BreakerCode.STORE_ERROR
    if key == "gate":
        with pytest.raises(StoreError):
            stack.gate.usage()


def test_an_absent_section_is_still_a_fresh_start(clock):
    store = MemoryStore()
    assert CircuitBreaker(store, 100, clock=clock).allowed()
    assert Presence(store, timedelta(hours=1), clock=clock).status().code is PresenceCode.NEVER_CHECKED_IN


def test_create_false_makes_a_missing_store_fail_closed(tmp_path, clock):
    path = tmp_path / "state.json"
    store = JsonFileStore(path, create=False)
    with pytest.raises(StoreError, match="create=False"):
        store.read()
    with pytest.raises(StoreError):
        store.mutate(lambda doc: doc.update(a=1))
    presence = Presence(store, timedelta(hours=1), clock=clock)
    breaker = CircuitBreaker(store, 100, clock=clock)
    assert presence.status().code is PresenceCode.STORE_ERROR
    assert breaker.allowed().code is BreakerCode.STORE_ERROR
    assert Gate(presence, breaker, 10, 10).check(1, "x").reason is Reason.STORE_ERROR
    assert not path.exists()  # nothing was created behind our back


def test_initialize_creates_the_store_once(tmp_path, clock):
    path = tmp_path / "state.json"
    store = JsonFileStore(path, create=False)
    assert store.initialize() is True and path.exists()
    assert store.initialize() is False
    presence = Presence(store, timedelta(hours=1), clock=clock)
    presence.checkin()
    assert presence.is_present()


def test_initialize_refuses_a_damaged_existing_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{ torn", encoding="ascii")
    with pytest.raises(StoreError):
        JsonFileStore(path, create=False).initialize()
    assert path.read_text(encoding="ascii") == "{ torn"


def test_a_deleted_store_forgets_a_trip_unless_create_is_false(tmp_path, clock):
    path = tmp_path / "state.json"
    CircuitBreaker(JsonFileStore(path), 100, clock=clock).record(-150)
    path.unlink()
    assert CircuitBreaker(JsonFileStore(path), 100, clock=clock).allowed()  # the default starts fresh (documented)
    path.unlink(missing_ok=True)
    guarded = CircuitBreaker(JsonFileStore(path, create=False), 100, clock=clock)
    assert guarded.allowed().code is BreakerCode.STORE_ERROR


def test_the_cli_no_create_flag_and_init(tmp_path, capsys, monkeypatch):
    for name in ("DEADMAN_STORE", "DEADMAN_AUDIT", "DEADMAN_WINDOW", "DEADMAN_THRESHOLD", "DEADMAN_BREAKER_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    state = str(tmp_path / "guard.json")
    assert main(["--store", state, "--no-create", "status"]) == 3
    assert "create=False" in capsys.readouterr().out
    assert main(["--store", state, "--no-create", "checkin"]) == 3
    capsys.readouterr()
    assert main(["--store", state, "init"]) == 0
    assert "created" in capsys.readouterr().out
    assert main(["--store", state, "init"]) == 0
    assert "already exists" in capsys.readouterr().out
    assert main(["--store", state, "--no-create", "checkin"]) == 0
    assert main(["--store", state, "--no-create", "status"]) == 0
    capsys.readouterr()


# -- 6. the audit log: own hash, last-line edits, anchors --------------------------------------------------------


def canonical_hash(body):
    text = json.dumps(body, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


@pytest.fixture
def five(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl", clock=ManualClock(), fsync=False)
    for i in range(5):
        log.append("spend", amount=str(10 * (i + 1)))
    return log


def lines_of(log):
    return log.path.read_bytes().split(b"\n")[:-1]


def test_every_record_carries_its_own_content_hash(five):
    for record in five.read():
        body = {k: v for k, v in record.items() if k != "hash"}
        assert record["hash"] == canonical_hash(body)


def test_editing_only_the_last_record_is_detected(five):
    lines = lines_of(five)
    last = json.loads(lines[4])
    last["amount"] = "1"
    lines[4] = json.dumps(last, separators=(",", ":")).encode()
    five.path.write_bytes(b"\n".join(lines) + b"\n")
    report = five.verify()
    assert not report.ok and any("line 5" in p and "own hash" in p for p in report.problems)


def test_an_attacker_who_recomputes_the_last_hash_is_caught_by_an_anchor(five):
    anchor = five.verify()
    lines = lines_of(five)
    last = json.loads(lines[4])
    last["amount"] = "1"
    last["hash"] = canonical_hash({k: v for k, v in last.items() if k != "hash"})
    lines[4] = json.dumps(last, separators=(",", ":")).encode()
    five.path.write_bytes(b"\n".join(lines) + b"\n")
    assert five.verify().ok  # internally consistent: nothing in the file alone can tell
    report = five.verify(expect_seq=anchor.last_seq, expect_hash=anchor.last_hash)
    assert not report.ok and any("different hash" in p for p in report.problems)


def test_truncation_is_caught_by_an_anchor_but_not_without_one(five):
    anchor = five.verify()
    five.path.write_bytes(b"\n".join(lines_of(five)[:3]) + b"\n")
    assert five.verify().ok
    report = five.verify(expect_seq=anchor.last_seq, expect_hash=anchor.last_hash)
    assert not report.ok and any("truncated" in p for p in report.problems)
    assert not five.verify(expect_seq=5).ok


def test_a_deleted_log_is_caught_by_an_anchor(five):
    anchor = five.verify()
    five.path.unlink()
    assert five.verify().ok  # a missing log is an empty log ...
    assert not five.verify(expect_seq=anchor.last_seq, expect_hash=anchor.last_hash).ok  # ... unless you hold an anchor


def test_an_anchor_still_verifies_after_the_log_grows(five):
    anchor = five.verify(expect_seq=3)
    assert anchor.ok
    mid = json.loads(lines_of(five)[2])["hash"]
    five.append("more")
    assert five.verify(expect_seq=3, expect_hash=mid).ok


def test_the_report_carries_the_anchor(five):
    report = five.verify()
    last = list(five.read())[-1]
    assert report.last_seq == 5 == last["seq"] and report.last_hash == last["hash"] and report.error is None


def test_an_anchor_hash_needs_an_anchor_seq(five):
    with pytest.raises(ValueError):
        five.verify(expect_hash="abc")


def test_a_record_without_its_own_hash_fails_verification(five):
    lines = lines_of(five)
    stripped = json.loads(lines[4])
    del stripped["hash"]
    lines[4] = json.dumps(stripped, separators=(",", ":")).encode()
    five.path.write_bytes(b"\n".join(lines) + b"\n")
    assert not five.verify().ok


def test_nan_is_refused_in_audit_fields(five):
    with pytest.raises(ValueError):
        five.append("bad", value=float("nan"))
    assert five.verify().ok and len(lines_of(five)) == 5


def test_the_cli_prints_an_anchor_and_checks_it(tmp_path, capsys, monkeypatch):
    for name in ("DEADMAN_STORE", "DEADMAN_AUDIT", "DEADMAN_WINDOW", "DEADMAN_THRESHOLD", "DEADMAN_BREAKER_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    state = str(tmp_path / "guard.json")
    for _ in range(3):
        main(["--store", state, "checkin"])
    capsys.readouterr()
    assert main(["--store", state, "audit", "--verify"]) == 0
    out = capsys.readouterr().out
    seq, digest = out.split("--expect-seq ")[1].split(" --expect-hash ")
    seq, digest = int(seq), digest.strip()
    assert main(["--store", state, "audit", "--verify", "--expect-seq", str(seq), "--expect-hash", digest]) == 0
    log = tmp_path / "guard.audit.jsonl"
    log.write_bytes(b"\n".join(log.read_bytes().split(b"\n")[:2]) + b"\n")  # cut the last record off
    capsys.readouterr()
    assert main(["--store", state, "audit", "--verify"]) == 0
    assert main(["--store", state, "audit", "--verify", "--expect-seq", str(seq), "--expect-hash", digest]) == 1
    assert "truncated" in capsys.readouterr().err


# -- 7. the schema must be exactly the integer 1 ---------------------------------------------------------------


@pytest.mark.parametrize("schema", ["true", "1.0", "1.00", '"1"', "null", "[1]"])
def test_schema_must_be_the_integer_one(tmp_path, schema):
    path = tmp_path / "state.json"
    path.write_text('{"schema": ' + schema + "}", encoding="ascii")
    with pytest.raises(StoreError):
        JsonFileStore(path).read()


# -- 8. CLI edge cases, exact sums -------------------------------------------------------------------------------


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    for name in ("DEADMAN_STORE", "DEADMAN_AUDIT", "DEADMAN_WINDOW", "DEADMAN_THRESHOLD", "DEADMAN_BREAKER_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    return str(tmp_path / "guard.json")


@pytest.mark.parametrize("option", ["--window", "--breaker-window"])
@pytest.mark.parametrize("value", ["99999999999999999w", "9" * 400 + "d", "100000d", "6000w"])
def test_an_overflowing_duration_exits_2_with_a_message(cli_env, capsys, option, value):
    assert main(["--store", cli_env, option, value, "status"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error:") and "Traceback" not in err


def test_huge_windows_are_refused_by_the_library_too(store):
    with pytest.raises(ValueError):
        Presence(store, timedelta.max)
    with pytest.raises(ValueError):
        CircuitBreaker(store, 100, timedelta(days=36_501))
    with pytest.raises(ValueError):
        Gate(Presence(store, timedelta(hours=1)), CircuitBreaker(store, 100), 1, 1, daily_window=timedelta.max)


def test_audit_verify_on_an_unreadable_log_exits_3(cli_env, capsys, tmp_path):
    (tmp_path / "guard.audit.jsonl").mkdir()  # a directory where the log should be
    assert main(["--store", cli_env, "audit", "--verify"]) == 3
    assert "FAIL CLOSED" in capsys.readouterr().err


def test_audit_tail_on_an_unreadable_log_exits_3(cli_env, capsys, tmp_path):
    (tmp_path / "guard.audit.jsonl").mkdir()
    assert main(["--store", cli_env, "audit"]) == 3
    capsys.readouterr()


def test_verify_reports_an_unreadable_log_as_an_error_not_as_damage(tmp_path):
    report = AuditLog(tmp_path).verify()
    assert report.ok is False and report.error is not None


def test_the_daily_limit_comparison_is_exact_beyond_28_digits(clock):
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=1), clock=clock)
    gate = Gate(presence, CircuitBreaker(store, 10**9, clock=clock), 10**16, "1000000000000000.000000000000000001")
    presence.checkin()
    assert gate.check(10**15, "fills the limit but for one tiny unit").allowed
    tiny = gate.check("0.000000000000000002", "exceeds it by exactly one tiny unit")
    assert tiny.reason is Reason.DAILY_LIMIT  # a rounded sum would have said the total fits
    assert gate.check("0.000000000000000001", "fits exactly").allowed
    usage = gate.usage()
    assert usage.remaining == 0 and usage.used == usage.limit


def test_remaining_budget_is_exact(clock):
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=1), clock=clock)
    gate = Gate(presence, CircuitBreaker(store, 10**9, clock=clock), 10**16, "1000000000000000.000000000000000009")
    presence.checkin()
    gate.check("0.000000000000000001", "tiny")
    assert str(gate.usage().remaining) == "1000000000000000.000000000000000008"


def test_the_breaker_trips_on_a_loss_equal_to_a_very_precise_threshold(clock):
    breaker = CircuitBreaker(MemoryStore(), "1000000000000000.000000000000000001", WEEK, clock=clock)
    status = breaker.record("-1000000000000000.000000000000000001")
    assert status.state is BreakerState.TRIPPED  # negating through the default context would round the loss down
    assert str(status.loss) == "1000000000000000.000000000000000001"
