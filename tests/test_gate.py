import dataclasses
from datetime import timedelta
from decimal import Decimal

import pytest
from helpers import BrokenStore

from deadman_breaker import (
    AuditLog,
    CircuitBreaker,
    DecisionState,
    Gate,
    GateError,
    JsonFileStore,
    MemoryStore,
    Outcome,
    Presence,
    Reason,
    StoreError,
)

HOUR = timedelta(hours=1)
MICRO = timedelta(microseconds=1)


def reason_of(call, *args, kind=GateError):
    with pytest.raises(kind) as info:
        call(*args)
    return info.value.reason


def allowed(stack, amount=10, purpose="supplies", **kwargs):
    decision = stack.gate.check(amount, purpose, **kwargs)
    assert decision.allowed, decision.detail
    return decision


# -- check: the allow path -----------------------------------------------------------------------------------


def test_an_allowed_check_is_a_pending_reservation(stack):
    decision = stack.gate.check(40, "licence renewal")
    assert decision.outcome is Outcome.ALLOW and decision.allowed
    assert decision.reason is None
    assert decision.state is DecisionState.PENDING
    assert decision.approved is False and decision.spent is False
    assert decision.amount == Decimal(40) and decision.purpose == "licence renewal"
    assert decision.created_at == stack.clock() and decision.expires_at == stack.clock() + HOUR
    assert len(decision.id) == 12


def test_decision_ids_are_unique(stack):
    ids = {stack.gate.check(1, "x").id for _ in range(50)}
    assert len(ids) == 50


def test_decisions_are_immutable_snapshots(stack):
    decision = allowed(stack)
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.amount = Decimal(1)  # type: ignore[misc]


def test_amounts_may_be_any_supported_type(stack):
    for amount in (5, 5.5, "5.50", Decimal("5.5")):
        assert stack.gate.check(amount, "x").allowed


def test_the_gate_borrows_store_and_clock_from_presence(stack):
    assert stack.gate.store is stack.store
    assert stack.gate.clock is stack.clock


def test_the_gate_can_use_its_own_store_and_clock(clock):
    presence_store, gate_store = MemoryStore(), MemoryStore()
    presence = Presence(presence_store, timedelta(hours=4), clock=clock)
    breaker = CircuitBreaker(presence_store, 500, clock=clock)
    gate = Gate(presence, breaker, 100, 250, store=gate_store)
    presence.checkin()
    decision = gate.check(10, "x")
    assert decision.allowed
    assert "gate" in gate_store.read() and "gate" not in presence_store.read()


# -- check: each denial and its reason code ------------------------------------------------------------------


def test_deny_operator_absent_when_nobody_checked_in(clock):
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=4), clock=clock)
    gate = Gate(presence, CircuitBreaker(store, 500, clock=clock), 100, 250)
    decision = gate.check(10, "x")
    assert decision.outcome is Outcome.DENY and not decision.allowed
    assert decision.reason is Reason.OPERATOR_ABSENT
    assert decision.state is DecisionState.DENIED
    assert "never checked in" in decision.detail


def test_deny_operator_absent_after_the_window_passes(stack):
    allowed(stack)
    stack.clock.advance(timedelta(hours=4) + MICRO)
    assert stack.gate.check(10, "x").reason is Reason.OPERATOR_ABSENT


def test_the_presence_window_edge_is_inclusive_in_the_gate_too(stack):
    stack.clock.advance(timedelta(hours=4))
    assert stack.gate.check(10, "x").allowed


def test_deny_breaker_tripped(stack):
    stack.breaker.record(-500)
    decision = stack.gate.check(10, "x")
    assert decision.reason is Reason.BREAKER_TRIPPED
    assert "two-step" in decision.detail


def test_deny_single_limit_and_its_boundary(stack):
    assert stack.gate.check(100, "at the limit").allowed
    decision = stack.gate.check("100.01", "over the limit")
    assert decision.reason is Reason.SINGLE_LIMIT
    assert "single-spend limit" in decision.detail


def test_deny_daily_limit_and_its_boundary(stack):
    assert stack.gate.check(100, "a").allowed
    assert stack.gate.check(100, "b").allowed
    assert stack.gate.check(50, "c").allowed  # exactly 250: allowed
    decision = stack.gate.check("0.01", "d")
    assert decision.reason is Reason.DAILY_LIMIT
    assert "daily limit" in decision.detail


def test_daily_limit_across_many_small_checks(stack):
    results = [stack.gate.check(10, f"n{i}").allowed for i in range(30)]
    assert results == [True] * 25 + [False] * 5
    assert stack.gate.usage().used == 250
    assert stack.gate.check(1, "one more").reason is Reason.DAILY_LIMIT


def test_denied_checks_reserve_nothing(stack):
    for _ in range(5):
        assert stack.gate.check(150, "too big").reason is Reason.SINGLE_LIMIT
    usage = stack.gate.usage()
    assert usage.used == 0 and usage.remaining == 250


def test_denial_priority_is_absent_then_tripped_then_single_then_daily(clock):
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=4), clock=clock)
    breaker = CircuitBreaker(store, 500, clock=clock)
    gate = Gate(presence, breaker, 100, 250)
    breaker.record(-500)
    assert gate.check(1000, "x").reason is Reason.OPERATOR_ABSENT  # absent beats tripped and over-limit
    presence.checkin()
    assert gate.check(1000, "x").reason is Reason.BREAKER_TRIPPED  # tripped beats over-limit


def test_single_limit_is_reported_before_the_daily_limit(stack):
    stack.gate.check(100, "a")
    stack.gate.check(100, "b")
    assert stack.gate.check(120, "c").reason is Reason.SINGLE_LIMIT  # also over the daily remainder


def test_store_error_in_the_gate_store_denies(clock):
    presence = Presence(MemoryStore(), timedelta(hours=4), clock=clock)
    presence.checkin()
    gate = Gate(presence, CircuitBreaker(MemoryStore(), 500, clock=clock), 100, 250, store=BrokenStore())
    decision = gate.check(10, "x")
    assert decision.reason is Reason.STORE_ERROR and decision.state is DecisionState.DENIED
    assert "failing closed" in decision.detail and len(decision.id) == 12


def test_store_error_in_the_presence_store_denies(clock):
    breaker_store = MemoryStore()
    presence = Presence(BrokenStore(), timedelta(hours=4), clock=clock)
    gate = Gate(presence, CircuitBreaker(breaker_store, 500, clock=clock), 100, 250, store=breaker_store)
    assert gate.check(10, "x").reason is Reason.STORE_ERROR


def test_store_error_in_the_breaker_store_denies(clock):
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=4), clock=clock)
    presence.checkin()
    gate = Gate(presence, CircuitBreaker(BrokenStore(), 500, clock=clock), 100, 250)
    decision = gate.check(10, "x")
    assert decision.reason is Reason.STORE_ERROR
    assert "breaker" in decision.detail


def test_a_corrupt_gate_section_denies(stack):
    stack.store.mutate(lambda doc: doc.update(gate={"decisions": {"abc": {"outcome": "allow"}}}))
    assert stack.gate.check(10, "x").reason is Reason.STORE_ERROR


@pytest.mark.parametrize("section", [None, "text", {"decisions": []}, {"nodecisions": {}}, []])
def test_a_malformed_gate_section_denies(stack, section):
    stack.store.mutate(lambda doc: doc.update(gate=section))
    assert stack.gate.check(10, "x").reason is Reason.STORE_ERROR


def test_a_corrupt_store_file_denies_everything(tmp_path, clock):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    presence = Presence(store, timedelta(hours=4), clock=clock)
    gate = Gate(presence, CircuitBreaker(store, 500, clock=clock), 100, 250)
    presence.checkin()
    assert gate.check(10, "x").allowed
    path.write_text("{ torn", encoding="ascii")
    decision = gate.check(10, "x")
    assert decision.reason is Reason.STORE_ERROR
    with pytest.raises(StoreError):
        gate.usage()


def test_no_log_no_permission(clock, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="ascii")
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=4), clock=clock)
    gate = Gate(presence, CircuitBreaker(store, 500, clock=clock), 100, 250, audit=AuditLog(blocker / "audit.jsonl"))
    presence.checkin()
    decision = gate.check(10, "x")
    assert decision.reason is Reason.STORE_ERROR
    assert gate.usage().used == 0  # nothing was reserved
    assert "gate" not in store.read() or store.read()["gate"]["decisions"] == {}


def test_a_denial_stands_even_if_it_cannot_be_logged(clock, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="ascii")
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=4), clock=clock)
    gate = Gate(presence, CircuitBreaker(store, 500, clock=clock), 100, 250, audit=AuditLog(blocker / "audit.jsonl"))
    presence.checkin()
    assert gate.check(500, "x").reason is Reason.SINGLE_LIMIT  # a denial, not an exception


# -- check: malformed requests are programming errors ---------------------------------------------------------


@pytest.mark.parametrize("amount", [0, -5, "0", "-0.01", float("nan"), float("inf"), "abc"])
def test_check_rejects_bad_amounts(stack, amount):
    with pytest.raises(ValueError):
        stack.gate.check(amount, "x")


@pytest.mark.parametrize("amount", [None, True, [1]])
def test_check_rejects_wrong_amount_types(stack, amount):
    with pytest.raises(TypeError):
        stack.gate.check(amount, "x")


@pytest.mark.parametrize("purpose", ["", "   ", "x" * 501])
def test_check_rejects_bad_purposes(stack, purpose):
    with pytest.raises(ValueError):
        stack.gate.check(10, purpose)


def test_check_rejects_a_bad_requester(stack):
    with pytest.raises(ValueError):
        stack.gate.check(10, "x", requester="")


def test_malformed_requests_leave_no_trace(stack):
    with pytest.raises(ValueError):
        stack.gate.check(-1, "x")
    assert stack.gate.usage().used == 0
    assert [r["event"] for r in stack.audit.read()] == ["checkin"]


# -- configuration -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_single": 0, "max_daily": 10},
        {"max_single": 10, "max_daily": 0},
        {"max_single": -1, "max_daily": 10},
        {"max_single": "nan", "max_daily": 10},
        {"max_single": 10, "max_daily": 10, "decision_ttl": timedelta(0)},
        {"max_single": 10, "max_daily": 10, "daily_window": timedelta(0)},
    ],
)
def test_invalid_gate_configuration(clock, store, kwargs):
    presence = Presence(store, HOUR, clock=clock)
    with pytest.raises(ValueError):
        Gate(presence, CircuitBreaker(store, 5, clock=clock), **kwargs)


# -- inspection ----------------------------------------------------------------------------------------------


def test_get_returns_the_current_snapshot(stack):
    decision = allowed(stack)
    assert stack.gate.get(decision.id) == decision
    stack.gate.approve(decision.id, "op-1")
    assert stack.gate.get(decision.id).state is DecisionState.APPROVED
    assert stack.gate.get("nope") is None


def test_get_reports_expiry_without_changing_anything(stack):
    decision = allowed(stack)
    stack.clock.advance(HOUR + MICRO)
    assert stack.gate.get(decision.id).state is DecisionState.EXPIRED


def test_usage_accounting(stack):
    first, second = allowed(stack, 30), allowed(stack, 20)
    stack.gate.approve(first.id, "op-1")
    stack.gate.spend(first.id)
    usage = stack.gate.usage()
    assert usage.spent == 30 and usage.reserved == 20
    assert usage.used == 50 and usage.remaining == 200 and usage.limit == 250
    stack.gate.release(second.id, "op-1")
    assert stack.gate.usage().reserved == 0


def test_decisions_persist_between_gate_objects(tmp_path, clock):
    store = JsonFileStore(tmp_path / "state.json")

    def build():
        presence = Presence(JsonFileStore(tmp_path / "state.json"), timedelta(hours=4), clock=clock)
        return Gate(presence, CircuitBreaker(JsonFileStore(tmp_path / "state.json"), 500, clock=clock), 100, 250)

    Presence(store, timedelta(hours=4), clock=clock).checkin()
    decision = build().check(60, "split across processes")
    build().approve(decision.id, "op-1")
    spent = build().spend(decision.id)
    assert spent.state is DecisionState.SPENT
    assert build().usage().spent == 60
