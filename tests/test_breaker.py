import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from helpers import BrokenStore, stamp

from deadman_breaker import (
    AuditLog,
    BreakerCode,
    BreakerState,
    BreakerTrippedError,
    CircuitBreaker,
    JsonFileStore,
    MemoryStore,
    StoreError,
)

ROOT = Path(__file__).resolve().parent.parent
WEEK = timedelta(days=7)
MICRO = timedelta(microseconds=1)


@pytest.fixture
def breaker(clock, store):
    return CircuitBreaker(store, 100, WEEK, clock=clock)


# -- tripping at the boundary --------------------------------------------------------------------------------


def test_a_fresh_breaker_is_closed_and_allows(breaker):
    verdict = breaker.allowed()
    assert verdict.ok and bool(verdict) and verdict.code is BreakerCode.OK
    status = breaker.status()
    assert status.state is BreakerState.CLOSED and status.net == 0 and status.loss == 0


def test_loss_below_the_threshold_stays_closed(breaker):
    status = breaker.record(-99)
    assert status.state is BreakerState.CLOSED
    assert status.net == -99 and status.loss == 99
    assert breaker.allowed()


def test_trips_exactly_at_the_threshold(breaker):
    status = breaker.record(-100)
    assert status.state is BreakerState.TRIPPED
    assert not breaker.allowed()


def test_one_cent_below_does_not_trip_and_one_cent_more_does(breaker):
    assert breaker.record("-99.99").state is BreakerState.CLOSED
    assert breaker.record("-0.01").state is BreakerState.TRIPPED


def test_decimal_arithmetic_is_exact(clock, store):
    breaker = CircuitBreaker(store, "0.3", WEEK, clock=clock)
    breaker.record(-0.1)
    assert breaker.status().state is BreakerState.CLOSED
    assert breaker.record(-0.2).state is BreakerState.TRIPPED  # 0.1 + 0.2 is exactly 0.3 here


def test_losses_accumulate_across_records(breaker):
    breaker.record(-40)
    breaker.record(-40)
    assert breaker.allowed()
    assert breaker.record(-20).state is BreakerState.TRIPPED


def test_gains_offset_losses_inside_the_window(breaker):
    breaker.record(-80)
    breaker.record(50)
    status = breaker.record(-60)
    assert status.net == -90 and status.state is BreakerState.CLOSED
    assert breaker.record(-10).state is BreakerState.TRIPPED


def test_a_gain_alone_never_trips(breaker):
    assert breaker.record(10_000).state is BreakerState.CLOSED
    assert breaker.status().loss == 0


def test_zero_outcomes_are_accepted(breaker):
    assert breaker.record(0).net == 0


# -- the rolling window --------------------------------------------------------------------------------------


def test_old_losses_age_out_of_the_window(breaker, clock):
    breaker.record(-60)
    clock.advance(WEEK + timedelta(seconds=1))
    status = breaker.record(-60)
    assert status.state is BreakerState.CLOSED and status.net == -60


def test_an_outcome_exactly_one_window_old_still_counts(breaker, clock):
    now = clock()
    assert breaker.record(-100, at=now - WEEK).state is BreakerState.TRIPPED


def test_an_outcome_older_than_the_window_does_not_count(breaker, clock):
    status = breaker.record(-1000, at=clock() - WEEK - MICRO)
    assert status.state is BreakerState.CLOSED and status.net == 0


def test_the_edge_is_crossed_as_time_passes(breaker, clock):
    breaker.record(-60)
    clock.advance(WEEK)
    assert breaker.status().net == -60  # exactly one window old: counts
    clock.advance(MICRO)
    assert breaker.status().net == 0  # one microsecond later: aged out


def test_backfilled_outcomes_use_their_own_timestamps(breaker, clock):
    breaker.record(-60, at=clock() - timedelta(days=6))
    assert breaker.record(-40, at=clock() - timedelta(days=1)).state is BreakerState.TRIPPED


def test_a_custom_window(clock, store):
    short = CircuitBreaker(store, 100, timedelta(hours=1), clock=clock)
    short.record(-60)
    clock.advance(timedelta(hours=1, seconds=1))
    assert short.record(-60).state is BreakerState.CLOSED


def test_expired_outcomes_are_dropped_from_the_store(breaker, clock, store):
    breaker.record(-1)
    clock.advance(timedelta(days=8))
    breaker.record(-1)
    assert len(store.read()["breaker"]["events"]) == 1


def test_record_rejects_outcomes_from_the_future(breaker, clock):
    breaker.record(-1, at=clock() + timedelta(seconds=60))  # within the skew tolerance
    with pytest.raises(ValueError):
        breaker.record(-1, at=clock() + timedelta(seconds=61))


def test_record_rejects_naive_timestamps(breaker):
    with pytest.raises(ValueError):
        breaker.record(-1, at=datetime(2030, 1, 1))


def test_record_converts_other_timezones(breaker, clock):
    local = clock().astimezone(timezone(timedelta(hours=5)))
    breaker.record(-100, at=local)
    assert breaker.status().net == -100


@pytest.mark.parametrize("amount", [float("nan"), float("inf"), "abc", "", None, True, [1], 10**30])
def test_record_rejects_bad_amounts(breaker, amount):
    with pytest.raises((ValueError, TypeError)):
        breaker.record(amount)
    assert breaker.status().net == 0


def test_record_notes_are_validated_and_stored(breaker, store):
    breaker.record(-5, note="refund batch 12")
    assert store.read()["breaker"]["events"][0]["note"] == "refund batch 12"
    with pytest.raises(ValueError):
        breaker.record(-5, note="x" * 201)
    with pytest.raises(ValueError):
        breaker.record(-5, note="  ")


def test_status_reports_the_numbers(breaker):
    breaker.record(-30)
    status = breaker.record(10)
    assert status.net == Decimal(-20) and status.loss == Decimal(20)
    assert status.threshold == Decimal(100) and status.window == WEEK
    assert status.tripped_at is None and status.reset_pending is False


def test_status_is_read_only(breaker, store):
    breaker.record(-5)
    before = store.read()
    breaker.status()
    breaker.evaluate()
    assert store.read() == before


def test_evaluate_on_a_clear_breaker_does_not_write(tmp_path, clock):
    path = tmp_path / "state.json"
    breaker = CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock)
    assert breaker.evaluate().state is BreakerState.CLOSED
    assert breaker.allowed()
    assert not path.exists()


# -- latching ------------------------------------------------------------------------------------------------


def test_stays_tripped_after_later_gains(breaker):
    breaker.record(-100)
    status = breaker.record(10_000)
    assert status.state is BreakerState.TRIPPED
    assert not breaker.allowed()


def test_stays_tripped_after_the_losses_age_out(breaker, clock):
    breaker.record(-100)
    clock.advance(timedelta(days=365))
    assert breaker.status().net == 0  # nothing left in the window ...
    verdict = breaker.allowed()
    assert not verdict and verdict.code is BreakerCode.TRIPPED  # ... and it is still tripped
    assert breaker.evaluate().state is BreakerState.TRIPPED


def test_tripped_at_is_remembered(breaker, clock):
    breaker.record(-100)
    tripped = clock()
    clock.advance(timedelta(days=2))
    assert breaker.status().tripped_at == tripped


def test_outcomes_are_still_recorded_while_tripped(breaker, store):
    breaker.record(-100)
    breaker.record(-5)
    assert len(store.read()["breaker"]["events"]) == 2


def test_latch_survives_a_restart_with_a_new_object_and_a_looser_threshold(tmp_path, clock):
    path = tmp_path / "state.json"
    CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock).record(-100)
    restarted = CircuitBreaker(JsonFileStore(path), 10_000, WEEK, clock=clock)
    assert not restarted.allowed()
    assert restarted.status().state is BreakerState.TRIPPED


def test_latch_is_visible_to_a_new_process(tmp_path, clock):
    path = tmp_path / "state.json"
    CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock).record(-100)
    code = (
        "import sys\n"
        "from deadman_breaker import CircuitBreaker, JsonFileStore\n"
        "verdict = CircuitBreaker(JsonFileStore(sys.argv[1]), 10**9).allowed()\n"
        "print(verdict.code.value)\n"
        "sys.exit(0 if verdict.ok else 7)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-c", code, str(path)], env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 7, proc.stderr
    assert proc.stdout.strip() == "tripped"


def test_evaluate_trips_on_outcomes_written_by_someone_else(breaker, clock, store):
    def write_events(doc):
        doc["breaker"] = {
            "state": "closed",
            "events": [{"at": stamp(clock()), "amount": "-500"}],
            "resets": 0,
            "last_reset": None,
            "pending_reset": None,
        }

    store.mutate(write_events)
    assert breaker.status().state is BreakerState.CLOSED  # read-only view reports what is stored
    verdict = breaker.allowed()
    assert not verdict and verdict.code is BreakerCode.TRIPPED
    assert store.read()["breaker"]["state"] == "tripped"  # and the latch was persisted


def test_allowed_explains_itself(breaker):
    assert "below the threshold" in breaker.allowed().detail
    breaker.record(-100)
    assert "two-step" in breaker.allowed().detail


def test_require_allowed(breaker):
    assert breaker.require_allowed().ok
    breaker.record(-100)
    with pytest.raises(BreakerTrippedError) as info:
        breaker.require_allowed()
    assert info.value.verdict.code is BreakerCode.TRIPPED


# -- failing closed ------------------------------------------------------------------------------------------


def test_unreadable_store_is_not_allowed_and_says_why(clock):
    breaker = CircuitBreaker(BrokenStore(), 100, WEEK, clock=clock)
    verdict = breaker.allowed()
    assert verdict.ok is False and not verdict
    assert verdict.code is BreakerCode.STORE_ERROR
    assert "failing closed" in verdict.detail and "disk on fire" in verdict.detail


def test_record_and_evaluate_raise_on_an_unreadable_store(clock):
    breaker = CircuitBreaker(BrokenStore(), 100, WEEK, clock=clock)
    with pytest.raises(StoreError):
        breaker.record(-1)
    with pytest.raises(StoreError):
        breaker.evaluate()
    with pytest.raises(StoreError):
        breaker.status()


@pytest.mark.parametrize("content", [b"{broken", b"", b"[]", b'{"schema": 1, "breaker": ', b'{"schema": 7}'], ids=str)
def test_corrupt_file_fails_closed(tmp_path, clock, content):
    path = tmp_path / "state.json"
    path.write_bytes(content)
    verdict = CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock).allowed()
    assert not verdict and verdict.code is BreakerCode.STORE_ERROR


def test_a_deleted_store_file_reads_as_a_fresh_closed_breaker(tmp_path, clock):
    # Documented limit: the latch lives in the file, so deleting the file clears it. Protect the file.
    path = tmp_path / "state.json"
    CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock).record(-100)
    path.unlink()
    assert CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock).allowed()


_NOW = "2030-01-01T00:00:00+00:00"


@pytest.mark.parametrize(
    "section",
    [
        None,  # present but null is corruption, not "no breaker yet"
        "text",
        [],
        {"state": "weird", "events": [], "resets": 0},
        {"state": "closed", "events": [{"seq": -1, "at": _NOW, "amount": "1"}], "resets": 0},
        {"state": "closed", "events": [{"seq": "1", "at": _NOW, "amount": "1"}], "resets": 0},
        {"state": "closed", "events": [{"seq": True, "at": _NOW, "amount": "1"}], "resets": 0},
        {"state": "closed", "events": [], "resets": 0, "last_seq": -3},
        {"state": "closed", "events": [], "resets": 0, "last_seq": 1.0},
        {"state": "closed", "events": [], "resets": 0, "reset_after_seq": "x"},
        {"state": "closed", "events": [], "resets": 0, "trip_unlogged": True},
        {"state": "closed", "events": [], "resets": 0, "trip_unlogged": "yes"},
        {"state": "closed", "events": "x", "resets": 0},
        {"state": "closed", "events": [1], "resets": 0},
        {"state": "closed", "events": [{"at": "bad", "amount": "1"}], "resets": 0},
        {"state": "closed", "events": [{"at": _NOW, "amount": 5}], "resets": 0},
        {"state": "closed", "events": [{"at": _NOW, "amount": "NaN"}], "resets": 0},
        {"state": "closed", "events": [{"at": _NOW, "amount": "1", "note": 5}], "resets": 0},
        {"state": "closed", "events": [{"amount": "1"}], "resets": 0},
        {"state": "closed", "events": []},
        {"state": "closed", "events": [], "resets": True},
        {"state": "closed", "events": [], "resets": "0"},
        {"state": "closed", "events": [], "resets": 0, "last_reset": "x"},
        {"state": "tripped", "events": [], "resets": 0},
        {"state": "tripped", "events": [], "resets": 0, "tripped_at": _NOW},
        {"state": "tripped", "events": [], "resets": 0, "tripped_at": _NOW, "trip_loss": "1", "pending_reset": 5},
        {"state": "closed", "events": [], "resets": 0, "pending_reset": {"requested_by": "x"}},
        {
            "state": "closed",
            "events": [],
            "resets": 0,
            "pending_reset": {
                "requested_by": "x",
                "requested_at": _NOW,
                "expires_at": _NOW,
                "salt": "s",
                "code_hash": "h",
                "attempts": 0,
            },
        },
    ],
)
def test_malformed_breaker_section_fails_closed(clock, section):
    breaker = CircuitBreaker(MemoryStore({"schema": 1, "breaker": section}), 100, WEEK, clock=clock)
    verdict = breaker.allowed()
    assert not verdict and verdict.code is BreakerCode.STORE_ERROR
    assert "corrupt" in verdict.detail


# -- configuration and audit ---------------------------------------------------------------------------------


@pytest.mark.parametrize("threshold", [0, -1, "0", "nan", "abc", float("inf")])
def test_invalid_threshold(store, threshold):
    with pytest.raises(ValueError):
        CircuitBreaker(store, threshold)


def test_invalid_configuration(store):
    with pytest.raises(ValueError):
        CircuitBreaker(store, 100, timedelta(0))
    with pytest.raises(ValueError):
        CircuitBreaker(store, 100, reset_ttl=timedelta(0))
    with pytest.raises(ValueError):
        CircuitBreaker(store, 100, max_reset_attempts=0)
    with pytest.raises(ValueError):
        CircuitBreaker(store, 100, max_clock_skew=timedelta(seconds=-1))


def test_threshold_property_is_a_decimal(store):
    assert CircuitBreaker(store, "12.5").threshold == Decimal("12.5")


def test_every_outcome_and_the_trip_are_written_to_the_audit_log(clock, store, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl", clock=clock, fsync=False)
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=audit)
    breaker.record(-60, note="first")
    breaker.record(-45)
    first, second, trip = list(audit.read())
    assert (first["event"], first["amount"], first["outcome_seq"], first["note"]) == ("outcome", "-60", 1, "first")
    assert (second["event"], second["amount"], second["outcome_seq"]) == ("outcome", "-45", 2)
    assert trip["event"] == "trip" and trip["loss"] == "105" and trip["threshold"] == "100"
    assert audit.verify().ok


def test_a_naive_clock_is_refused(store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=lambda: datetime(2030, 1, 1))
    with pytest.raises(ValueError):
        breaker.record(-1)
