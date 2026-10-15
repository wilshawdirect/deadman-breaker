from datetime import datetime, timedelta

import pytest
from helpers import BrokenStore

from deadman_breaker import (
    AuditError,
    AuditLog,
    JsonFileStore,
    MemoryStore,
    OperatorAbsentError,
    Presence,
    PresenceCode,
    StoreError,
)

WINDOW = timedelta(hours=1)
MICRO = timedelta(microseconds=1)


@pytest.fixture
def presence(clock, store):
    return Presence(store, WINDOW, clock=clock)


def test_never_checked_in_is_absent(presence):
    status = presence.status()
    assert status.present is False
    assert status.code is PresenceCode.NEVER_CHECKED_IN
    assert status.last_checkin is None and status.age is None
    assert presence.is_present() is False
    assert not status  # truthiness follows `present`


def test_checkin_makes_the_operator_present(presence, clock):
    returned = presence.checkin("op-1")
    assert returned == clock()
    status = presence.status()
    assert status.present and status.code is PresenceCode.OK
    assert status.checked_in_by == "op-1"
    assert status.last_checkin == clock()
    assert status.age == timedelta(0)
    assert presence.is_present() is True
    assert bool(status)


@pytest.mark.parametrize(
    "age, expected",
    [
        (timedelta(0), True),
        (WINDOW - MICRO, True),
        (WINDOW, True),  # the edge is inclusive
        (WINDOW + MICRO, False),
        (WINDOW * 2, False),
        (timedelta(days=400), False),
    ],
)
def test_window_edges(presence, clock, age, expected):
    presence.checkin()
    clock.advance(age)
    assert presence.is_present() is expected
    status = presence.status()
    assert status.age == age
    assert status.code is (PresenceCode.OK if expected else PresenceCode.EXPIRED)


def test_expired_status_explains_itself(presence, clock):
    presence.checkin("op-1")
    clock.advance(WINDOW + timedelta(minutes=5))
    status = presence.status()
    assert status.last_checkin is not None and status.checked_in_by == "op-1"
    assert "ago" in status.detail and "window" in status.detail


def test_a_new_checkin_restarts_the_window(presence, clock):
    presence.checkin()
    clock.advance(timedelta(minutes=50))
    presence.checkin()
    clock.advance(timedelta(minutes=50))
    assert presence.is_present()
    clock.advance(timedelta(minutes=11))
    assert not presence.is_present()


def test_default_identity_is_operator(presence):
    presence.checkin()
    assert presence.status().checked_in_by == "operator"


@pytest.mark.parametrize("who", ["", "   ", "x" * 81, "a\nb", "tab\there"])
def test_checkin_rejects_bad_identities(presence, who):
    with pytest.raises(ValueError):
        presence.checkin(who)
    assert not presence.is_present()


def test_require_presence_returns_the_status_when_present(presence):
    presence.checkin()
    assert presence.require_presence().present


def test_require_presence_raises_with_the_status_when_absent(presence, clock):
    with pytest.raises(OperatorAbsentError) as info:
        presence.require_presence()
    assert info.value.status.code is PresenceCode.NEVER_CHECKED_IN
    presence.checkin()
    clock.advance(WINDOW + MICRO)
    with pytest.raises(OperatorAbsentError) as info:
        presence.require_presence()
    assert info.value.status.code is PresenceCode.EXPIRED
    assert str(info.value) == info.value.status.detail


def test_a_future_dated_checkin_beyond_the_skew_is_distrusted(presence, clock):
    presence.checkin()
    clock.advance(timedelta(seconds=-61))
    status = presence.status()
    assert status.present is False and status.code is PresenceCode.CLOCK_SKEW


def test_a_small_clock_skew_is_tolerated(presence, clock):
    presence.checkin()
    clock.advance(timedelta(seconds=-60))
    assert presence.is_present()


def test_max_clock_skew_is_configurable(clock, store):
    strict = Presence(store, WINDOW, clock=clock, max_clock_skew=timedelta(0))
    strict.checkin()
    clock.advance(-MICRO)
    assert strict.status().code is PresenceCode.CLOCK_SKEW


def test_unreadable_store_reads_as_absent_not_as_present(clock):
    presence = Presence(BrokenStore(), WINDOW, clock=clock)
    status = presence.status()
    assert status.present is False and status.code is PresenceCode.STORE_ERROR
    assert "disk on fire" in status.detail
    assert presence.is_present() is False
    with pytest.raises(OperatorAbsentError) as info:
        presence.require_presence()
    assert info.value.status.code is PresenceCode.STORE_ERROR


def test_checkin_on_an_unreadable_store_raises(clock):
    with pytest.raises(StoreError):
        Presence(BrokenStore(), WINDOW, clock=clock).checkin()


def test_corrupt_file_reads_as_absent(tmp_path, clock):
    path = tmp_path / "state.json"
    presence = Presence(JsonFileStore(path), WINDOW, clock=clock)
    presence.checkin()
    path.write_text("{ torn", encoding="ascii")
    status = presence.status()
    assert status.present is False and status.code is PresenceCode.STORE_ERROR
    assert "corrupt" in status.detail


@pytest.mark.parametrize(
    "section",
    [
        None,  # present but null is corruption, not "never checked in"
        "text",
        [],
        {"by": "op"},
        {"last_checkin": "2030-01-01T00:00:00+00:00"},
        {"last_checkin": 5, "by": "op"},
        {"last_checkin": "2030-01-01T00:00:00+00:00", "by": 5},
        {"last_checkin": "not a time", "by": "op"},
        {"last_checkin": "2030-01-01T00:00:00", "by": "op"},  # naive
    ],
)
def test_malformed_presence_section_fails_closed(clock, section):
    presence = Presence(MemoryStore({"schema": 1, "presence": section}), WINDOW, clock=clock)
    status = presence.status()
    assert status.present is False and status.code is PresenceCode.STORE_ERROR


def test_state_survives_a_restart(tmp_path, clock):
    path = tmp_path / "state.json"
    Presence(JsonFileStore(path), WINDOW, clock=clock).checkin("op-1")
    clock.advance(timedelta(minutes=30))
    again = Presence(JsonFileStore(path), WINDOW, clock=clock)  # a fresh object, as after a restart
    assert again.is_present() and again.status().checked_in_by == "op-1"


def test_invalid_configuration(clock, store):
    with pytest.raises(ValueError):
        Presence(store, timedelta(0), clock=clock)
    with pytest.raises(ValueError):
        Presence(store, timedelta(hours=-1), clock=clock)
    with pytest.raises(ValueError):
        Presence(store, WINDOW, clock=clock, max_clock_skew=timedelta(seconds=-1))


def test_a_naive_clock_is_refused(store):
    presence = Presence(store, WINDOW, clock=lambda: datetime(2030, 1, 1))
    with pytest.raises(ValueError):
        presence.status()


def test_checkin_is_written_to_the_audit_log(clock, store, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl", clock=clock, fsync=False)
    Presence(store, WINDOW, clock=clock, audit=audit).checkin("op-1")
    (record,) = list(audit.read())
    assert record["event"] == "checkin" and record["by"] == "op-1" and record["window_s"] == 3600.0


def test_checkin_fails_closed_when_the_audit_log_is_unwritable(clock, store, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="ascii")
    presence = Presence(store, WINDOW, clock=clock, audit=AuditLog(blocker / "audit.jsonl"))
    with pytest.raises(AuditError):
        presence.checkin()
    assert presence.is_present() is False  # nothing was recorded
