import re
from datetime import timedelta

import pytest

from deadman_breaker import (
    AuditError,
    AuditLog,
    BreakerState,
    CircuitBreaker,
    JsonFileStore,
    ResetError,
    ResetReason,
)

WEEK = timedelta(days=7)
TTL = timedelta(minutes=15)
MICRO = timedelta(microseconds=1)


@pytest.fixture
def tripped(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-100)
    return breaker


def refusal(call, *args) -> ResetReason:
    with pytest.raises(ResetError) as info:
        call(*args)
    return info.value.reason


# -- step one ------------------------------------------------------------------------------------------------


def test_cannot_request_a_reset_when_not_tripped(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    assert refusal(breaker.request_reset, "op-a") is ResetReason.NOT_TRIPPED


def test_request_returns_a_readable_one_time_code(tripped, clock):
    request = tripped.request_reset("op-a")
    assert re.fullmatch(r"[A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{4}", request.code)
    assert request.requested_by == "op-a"
    assert request.requested_at == clock()
    assert request.expires_at == clock() + TTL
    assert request.code not in repr(request)


def test_codes_are_not_repeated(tripped):
    codes = {tripped.request_reset("op-a").code for _ in range(20)}
    assert len(codes) == 20


def test_request_is_visible_in_the_status(tripped, clock):
    assert tripped.status().reset_pending is False
    request = tripped.request_reset("op-a")
    status = tripped.status()
    assert status.reset_pending is True and status.reset_expires_at == request.expires_at
    assert status.state is BreakerState.TRIPPED


def test_a_pending_request_does_not_close_the_breaker(tripped):
    tripped.request_reset("op-a")
    assert not tripped.allowed()


def test_the_code_is_stored_only_as_a_salted_hash(tmp_path, clock):
    path = tmp_path / "state.json"
    breaker = CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock)
    breaker.record(-100)
    request = breaker.request_reset("op-a")
    text = path.read_text(encoding="ascii")
    assert request.code not in text and request.code.replace("-", "") not in text
    assert "code_hash" in text and "salt" in text


def test_a_new_request_invalidates_the_previous_code(tripped):
    first = tripped.request_reset("op-a")
    second = tripped.request_reset("op-a")
    assert refusal(tripped.confirm_reset, "op-b", first.code) is ResetReason.BAD_CODE
    tripped.confirm_reset("op-b", second.code)
    assert tripped.allowed()


def test_request_identity_is_validated(tripped):
    with pytest.raises(ValueError):
        tripped.request_reset("  ")


# -- step two ------------------------------------------------------------------------------------------------


def test_the_right_code_closes_the_breaker(tripped):
    request = tripped.request_reset("op-a")
    status = tripped.confirm_reset("op-b", request.code)
    assert status.state is BreakerState.CLOSED and status.tripped_at is None and status.reset_pending is False
    assert tripped.allowed()


@pytest.mark.parametrize(
    "transform", [str.lower, lambda c: c.replace("-", ""), lambda c: f"  {c} ", lambda c: c.replace("-", " ")]
)
def test_code_entry_is_forgiving_about_case_and_separators(tripped, transform):
    request = tripped.request_reset("op-a")
    tripped.confirm_reset("op-b", transform(request.code))
    assert tripped.allowed()


def test_a_wrong_code_is_refused_and_the_breaker_stays_tripped(tripped):
    tripped.request_reset("op-a")
    assert refusal(tripped.confirm_reset, "op-b", "AAAA-BBBB") is ResetReason.BAD_CODE
    assert not tripped.allowed()
    assert tripped.status().reset_pending is True  # one wrong guess does not void the request


def test_the_right_code_still_works_after_two_wrong_guesses(tripped):
    request = tripped.request_reset("op-a")
    for _ in range(2):
        assert refusal(tripped.confirm_reset, "op-b", "WRONG-000") is ResetReason.BAD_CODE
    tripped.confirm_reset("op-b", request.code)
    assert tripped.allowed()


def test_three_wrong_guesses_void_the_request_even_for_the_right_code(tripped):
    request = tripped.request_reset("op-a")
    assert refusal(tripped.confirm_reset, "op-b", "WRONG-000") is ResetReason.BAD_CODE
    assert refusal(tripped.confirm_reset, "op-b", "WRONG-001") is ResetReason.BAD_CODE
    assert refusal(tripped.confirm_reset, "op-b", "WRONG-002") is ResetReason.TOO_MANY_ATTEMPTS
    assert tripped.status().reset_pending is False
    assert refusal(tripped.confirm_reset, "op-b", request.code) is ResetReason.NO_REQUEST
    assert not tripped.allowed()


def test_max_reset_attempts_is_configurable(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, max_reset_attempts=1)
    breaker.record(-100)
    breaker.request_reset("op-a")
    assert refusal(breaker.confirm_reset, "op-b", "WRONG-000") is ResetReason.TOO_MANY_ATTEMPTS


def test_wrong_guesses_are_counted_across_processes(tmp_path, clock):
    path = tmp_path / "state.json"
    first = CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock)
    first.record(-100)
    request = first.request_reset("op-a")
    refusal(first.confirm_reset, "op-b", "WRONG-000")
    second = CircuitBreaker(JsonFileStore(path), 100, WEEK, clock=clock)  # a fresh object, as in another process
    refusal(second.confirm_reset, "op-b", "WRONG-001")
    assert refusal(first.confirm_reset, "op-b", "WRONG-002") is ResetReason.TOO_MANY_ATTEMPTS
    assert refusal(second.confirm_reset, "op-b", request.code) is ResetReason.NO_REQUEST


def test_a_code_works_only_once(tripped, clock):
    request = tripped.request_reset("op-a")
    tripped.confirm_reset("op-b", request.code)
    tripped.record(-100)  # trips again
    assert not tripped.allowed()
    assert refusal(tripped.confirm_reset, "op-b", request.code) is ResetReason.NO_REQUEST


def test_confirm_without_a_request(tripped):
    assert refusal(tripped.confirm_reset, "op-b", "ABCD-EFGH") is ResetReason.NO_REQUEST


def test_confirm_when_nothing_is_tripped(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    assert refusal(breaker.confirm_reset, "op-b", "ABCD-EFGH") is ResetReason.NOT_TRIPPED


def test_confirm_checks_argument_types(tripped):
    with pytest.raises(TypeError):
        tripped.confirm_reset("op-b", 12345678)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        tripped.confirm_reset("", "ABCD-EFGH")


def test_the_code_expires_after_the_ttl_not_before(tripped, clock):
    request = tripped.request_reset("op-a")
    clock.advance(TTL)  # exactly at the expiry: still valid
    assert tripped.confirm_reset("op-b", request.code).state is BreakerState.CLOSED


def test_the_code_is_refused_one_microsecond_after_the_ttl(tripped, clock):
    request = tripped.request_reset("op-a")
    clock.advance(TTL + MICRO)
    assert refusal(tripped.confirm_reset, "op-b", request.code) is ResetReason.EXPIRED
    assert tripped.status().reset_pending is False  # the stale request is cleared
    assert refusal(tripped.confirm_reset, "op-b", request.code) is ResetReason.NO_REQUEST
    fresh = tripped.request_reset("op-a")  # and a new one works
    tripped.confirm_reset("op-b", fresh.code)
    assert tripped.allowed()


def test_reset_ttl_is_configurable(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, reset_ttl=timedelta(seconds=30))
    breaker.record(-100)
    request = breaker.request_reset("op-a")
    assert request.expires_at == clock() + timedelta(seconds=30)
    clock.advance(timedelta(seconds=31))
    assert refusal(breaker.confirm_reset, "op-b", request.code) is ResetReason.EXPIRED


# -- the two-person rule -------------------------------------------------------------------------------------


def test_the_same_person_may_confirm_by_default(tripped):
    request = tripped.request_reset("op-a")
    tripped.confirm_reset("op-a", request.code)
    assert tripped.allowed()


@pytest.fixture
def strict(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, require_distinct_people=True)
    breaker.record(-100)
    return breaker


@pytest.mark.parametrize("confirmer", ["op-a", "OP-A", "  op-a  "])
def test_same_person_is_refused_when_two_people_are_required(strict, confirmer):
    request = strict.request_reset("op-a")
    assert refusal(strict.confirm_reset, confirmer, request.code) is ResetReason.SAME_PERSON
    assert not strict.allowed()


def test_a_same_person_refusal_does_not_use_up_attempts_or_test_the_code(strict):
    request = strict.request_reset("op-a")
    for _ in range(5):
        assert refusal(strict.confirm_reset, "op-a", "WRONG-000") is ResetReason.SAME_PERSON
    strict.confirm_reset("op-b", request.code)
    assert strict.allowed()


def test_a_different_person_can_confirm_when_two_people_are_required(strict):
    request = strict.request_reset("op-a")
    strict.confirm_reset("op-b", request.code)
    assert strict.allowed()


# -- what a reset does ---------------------------------------------------------------------------------------


def test_the_breaker_does_not_re_trip_on_the_losses_it_was_reset_for(tripped):
    tripped.confirm_reset("op-b", tripped.request_reset("op-a").code)
    assert tripped.allowed()
    assert tripped.evaluate().state is BreakerState.CLOSED
    assert tripped.status().net == 0


def test_after_a_reset_new_losses_count_from_zero(tripped):
    tripped.confirm_reset("op-b", tripped.request_reset("op-a").code)
    assert tripped.record(-99).state is BreakerState.CLOSED
    assert tripped.record(-1).state is BreakerState.TRIPPED


def test_a_second_trip_needs_a_second_reset(tripped):
    tripped.confirm_reset("op-b", tripped.request_reset("op-a").code)
    tripped.record(-100)
    assert not tripped.allowed()
    assert refusal(tripped.confirm_reset, "op-b", "ABCD-EFGH") is ResetReason.NO_REQUEST


def test_a_reset_is_recorded_in_the_state(tripped, store, clock):
    tripped.confirm_reset("op-b", tripped.request_reset("op-a").code)
    section = store.read()["breaker"]
    assert section["resets"] == 1
    assert section["last_reset"]["by"] == "op-b" and section["last_reset"]["requested_by"] == "op-a"
    assert section["last_reset"]["net_at_reset"] == "-100"
    assert section["last_reset"]["baseline_seq"] == str(section["reset_after_seq"]) == "1"
    assert section["pending_reset"] is None
    assert len(section["events"]) == 1  # kept as evidence; it just no longer counts


def test_a_custom_code_source(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, code_source=lambda: "ABCD-2345")
    breaker.record(-100)
    assert breaker.request_reset("op-a").code == "ABCD-2345"
    breaker.confirm_reset("op-b", "abcd2345")
    assert breaker.allowed()


def test_a_weak_custom_code_is_rejected(clock, store):
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, code_source=lambda: "1234")
    breaker.record(-100)
    with pytest.raises(ValueError):
        breaker.request_reset("op-a")


def test_refusal_exceptions_carry_a_reason_and_a_message(tripped):
    with pytest.raises(ResetError) as info:
        tripped.confirm_reset("op-b", "ABCD-EFGH")
    assert info.value.reason is ResetReason.NO_REQUEST
    assert "no reset" in str(info.value)


# -- audit ---------------------------------------------------------------------------------------------------


def test_the_reset_trail_is_audited_without_the_code(clock, store, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl", clock=clock, fsync=False)
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock, audit=audit, require_distinct_people=True)
    breaker.record(-100)
    request = breaker.request_reset("op-a")
    refusal(breaker.confirm_reset, "op-a", request.code)
    breaker.confirm_reset("op-b", request.code)
    events = [(r["event"], r.get("by"), r.get("reason")) for r in audit.read()]
    assert events == [
        ("outcome", None, None),
        ("trip", None, None),
        ("reset_requested", "op-a", None),
        ("reset_refused", "op-a", "same_person"),
        ("reset_confirmed", "op-b", None),
    ]
    log_text = (tmp_path / "audit.jsonl").read_text(encoding="ascii")
    assert request.code not in log_text and request.code.replace("-", "") not in log_text
    assert audit.verify().ok


def test_refusals_stand_even_if_the_audit_log_is_unavailable(clock, store, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="ascii")
    breaker = CircuitBreaker(store, 100, WEEK, clock=clock)
    breaker.record(-100)
    logged = CircuitBreaker(store, 100, WEEK, clock=clock, audit=AuditLog(blocker / "audit.jsonl"))
    assert refusal(logged.confirm_reset, "op-b", "ABCD-EFGH") is ResetReason.NO_REQUEST


def test_a_reset_that_cannot_be_logged_does_not_happen(clock, store, tmp_path):
    good = CircuitBreaker(store, 100, WEEK, clock=clock)
    good.record(-100)
    request = good.request_reset("op-a")
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="ascii")
    logged = CircuitBreaker(store, 100, WEEK, clock=clock, audit=AuditLog(blocker / "audit.jsonl"))
    with pytest.raises(AuditError):
        logged.confirm_reset("op-b", request.code)
    assert not good.allowed()
