from datetime import UTC, datetime, timedelta, timezone

import pytest

from deadman_breaker import ManualClock, utc_now
from deadman_breaker.clock import ensure_aware, parse_iso, read_clock, to_iso


def test_utc_now_is_aware_and_close_to_real_time():
    now = utc_now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    assert abs((datetime.now(UTC) - now).total_seconds()) < 5


def test_manual_clock_advances_and_sets():
    clock = ManualClock(datetime(2031, 5, 6, 7, 8, tzinfo=UTC))
    assert clock() == datetime(2031, 5, 6, 7, 8, tzinfo=UTC)
    assert clock.advance(timedelta(minutes=2)) == datetime(2031, 5, 6, 7, 10, tzinfo=UTC)
    assert clock() == datetime(2031, 5, 6, 7, 10, tzinfo=UTC)
    clock.advance(timedelta(minutes=-10))
    assert clock() == datetime(2031, 5, 6, 7, 0, tzinfo=UTC)
    assert clock.set(datetime(2040, 1, 1, tzinfo=UTC)) == datetime(2040, 1, 1, tzinfo=UTC)


def test_manual_clock_default_start_is_fixed():
    assert ManualClock()() == ManualClock()()


def test_manual_clock_rejects_naive_start():
    with pytest.raises(ValueError):
        ManualClock(datetime(2030, 1, 1))
    with pytest.raises(ValueError):
        ManualClock().set(datetime(2030, 1, 1))


def test_ensure_aware_converts_to_utc():
    plus_two = timezone(timedelta(hours=2))
    value = ensure_aware(datetime(2030, 1, 1, 12, 0, tzinfo=plus_two))
    assert value == datetime(2030, 1, 1, 10, 0, tzinfo=UTC)
    assert value.utcoffset() == timedelta(0)


def test_ensure_aware_rejects_naive_and_non_datetimes():
    with pytest.raises(ValueError):
        ensure_aware(datetime(2030, 1, 1))
    with pytest.raises(TypeError):
        ensure_aware("2030-01-01")  # type: ignore[arg-type]


def test_iso_round_trip_keeps_microseconds():
    value = datetime(2030, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
    text = to_iso(value)
    assert text == "2030-01-02T03:04:05.678901+00:00"
    assert parse_iso(text) == value


def test_parse_iso_accepts_z_and_rejects_naive_and_garbage():
    assert parse_iso("2030-01-01T00:00:00Z") == datetime(2030, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError):
        parse_iso("2030-01-01T00:00:00")
    with pytest.raises(ValueError):
        parse_iso("yesterday")


def test_read_clock_rejects_a_naive_clock():
    with pytest.raises(ValueError):
        read_clock(lambda: datetime(2030, 1, 1))
