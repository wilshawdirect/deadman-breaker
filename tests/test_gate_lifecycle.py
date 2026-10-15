import json
from datetime import timedelta

import pytest
from helpers import FlakyStore

from deadman_breaker import (
    ApprovalError,
    AuditLog,
    CircuitBreaker,
    DecisionState,
    Gate,
    GateError,
    MemoryStore,
    Presence,
    Reason,
    SpendRefusedError,
)

HOUR = timedelta(hours=1)
MICRO = timedelta(microseconds=1)


def spend_refusal(stack, decision_id):
    with pytest.raises(SpendRefusedError) as info:
        stack.gate.spend(decision_id)
    return info.value.reason


def approve_refusal(stack, decision_id, approver="op-1"):
    with pytest.raises(ApprovalError) as info:
        stack.gate.approve(decision_id, approver)
    return info.value.reason


def approved(stack, amount=10, **kwargs):
    decision = stack.gate.check(amount, "supplies", **kwargs)
    assert decision.allowed, decision.detail
    return stack.gate.approve(decision.id, "op-1")


# -- approve -------------------------------------------------------------------------------------------------


def test_approve_marks_an_allow_as_human_approved(stack):
    decision = stack.gate.check(10, "x")
    result = stack.gate.approve(decision.id, "op-1")
    assert result.approved and result.approved_by == "op-1" and result.approved_at == stack.clock()
    assert result.state is DecisionState.APPROVED and result.spent is False
    assert stack.gate.get(decision.id).approved_by == "op-1"


def test_approve_does_not_use_up_budget_again(stack):
    decision = stack.gate.check(100, "x")
    stack.gate.approve(decision.id, "op-1")
    assert stack.gate.usage().used == 100


def test_approve_unknown_decision(stack):
    assert approve_refusal(stack, "does-not-exist") is Reason.UNKNOWN_DECISION
    assert approve_refusal(stack, None) is Reason.UNKNOWN_DECISION  # type: ignore[arg-type]


def test_a_denied_decision_cannot_be_approved(stack):
    denied = stack.gate.check(500, "too big")
    assert approve_refusal(stack, denied.id) is Reason.NOT_ALLOWED


def test_approving_twice_is_refused(stack):
    decision = stack.gate.check(10, "x")
    stack.gate.approve(decision.id, "op-1")
    assert approve_refusal(stack, decision.id, "op-2") is Reason.ALREADY_APPROVED
    assert stack.gate.get(decision.id).approved_by == "op-1"  # the first approval stands


def test_an_expired_decision_cannot_be_approved_but_the_edge_is_inclusive(stack):
    on_the_edge = stack.gate.check(10, "x")
    late = stack.gate.check(10, "y")
    stack.clock.advance(HOUR)
    assert stack.gate.approve(on_the_edge.id, "op-1").approved
    stack.clock.advance(MICRO)
    assert approve_refusal(stack, late.id) is Reason.EXPIRED


def test_a_spent_or_released_decision_cannot_be_approved(stack):
    spent = approved(stack)
    stack.gate.spend(spent.id)
    assert approve_refusal(stack, spent.id) is Reason.ALREADY_SPENT
    released = stack.gate.check(10, "x")
    stack.gate.release(released.id, "op-1")
    assert approve_refusal(stack, released.id) is Reason.RELEASED


def test_approver_identity_is_validated(stack):
    decision = stack.gate.check(10, "x")
    with pytest.raises(ValueError):
        stack.gate.approve(decision.id, "")
    assert not stack.gate.get(decision.id).approved


def test_the_requester_cannot_approve_their_own_request(stack):
    decision = stack.gate.check(10, "x", requester="agent-7")
    assert approve_refusal(stack, decision.id, "agent-7") is Reason.SELF_APPROVAL
    assert approve_refusal(stack, decision.id, " AGENT-7 ") is Reason.SELF_APPROVAL
    assert not stack.gate.get(decision.id).approved
    assert stack.gate.approve(decision.id, "op-1").approved


def test_self_approval_can_be_switched_off(stack):
    gate = Gate(stack.presence, stack.breaker, 100, 250, forbid_self_approval=False)
    decision = gate.check(10, "x", requester="agent-7")
    assert gate.approve(decision.id, "agent-7").approved


def test_no_requester_means_no_self_approval_check(stack):
    decision = stack.gate.check(10, "x")
    assert stack.gate.approve(decision.id, "agent-7").approved


# -- spend ---------------------------------------------------------------------------------------------------


def test_spend_consumes_an_approved_decision(stack):
    decision = approved(stack, 40)
    spent = stack.gate.spend(decision.id)
    assert spent.state is DecisionState.SPENT and spent.spent and spent.spent_at == stack.clock()
    usage = stack.gate.usage()
    assert usage.spent == 40 and usage.reserved == 0


def test_spend_refuses_an_unapproved_allow(stack):
    decision = stack.gate.check(10, "x")
    assert spend_refusal(stack, decision.id) is Reason.NOT_APPROVED
    assert stack.gate.get(decision.id).state is DecisionState.PENDING
    assert stack.gate.usage().spent == 0


def test_spend_refuses_a_denied_decision(stack):
    denied = stack.gate.check(500, "too big")
    assert spend_refusal(stack, denied.id) is Reason.NOT_ALLOWED


def test_spend_refuses_unknown_and_malformed_ids(stack):
    assert spend_refusal(stack, "nope") is Reason.UNKNOWN_DECISION
    assert spend_refusal(stack, "") is Reason.UNKNOWN_DECISION
    assert spend_refusal(stack, None) is Reason.UNKNOWN_DECISION
    assert spend_refusal(stack, 12345) is Reason.UNKNOWN_DECISION


def test_a_decision_can_be_spent_only_once(stack):
    decision = approved(stack)
    stack.gate.spend(decision.id)
    assert spend_refusal(stack, decision.id) is Reason.ALREADY_SPENT
    assert stack.gate.usage().spent == 10


def test_spend_refuses_a_released_decision(stack):
    decision = approved(stack)
    stack.gate.release(decision.id, "op-1")
    assert spend_refusal(stack, decision.id) is Reason.RELEASED


def test_spend_refuses_an_expired_approval(stack):
    decision = approved(stack)
    stack.clock.advance(HOUR)
    assert stack.gate.spend(decision.id).spent  # the edge is inclusive
    late = approved(stack)
    stack.clock.advance(HOUR + MICRO)
    assert spend_refusal(stack, late.id) is Reason.EXPIRED


@pytest.fixture
def long_lived(stack):
    """A gate whose decisions outlive the 4 h presence window."""
    return Gate(stack.presence, stack.breaker, 100, 250, decision_ttl=timedelta(hours=10))


def test_spend_rechecks_that_the_operator_is_still_present(stack, long_lived):
    decision = long_lived.check(10, "x")
    long_lived.approve(decision.id, "op-1")
    stack.clock.advance(timedelta(hours=5))  # past the presence window, inside the decision lifetime
    with pytest.raises(SpendRefusedError) as info:
        long_lived.spend(decision.id)
    assert info.value.reason is Reason.OPERATOR_ABSENT
    stack.presence.checkin("op-1")
    assert long_lived.spend(decision.id).spent


def test_spend_rechecks_the_breaker(stack):
    decision = approved(stack)
    stack.breaker.record(-500)
    assert spend_refusal(stack, decision.id) is Reason.BREAKER_TRIPPED
    assert stack.gate.get(decision.id).state is DecisionState.APPROVED  # still approved, but not spendable


def test_spend_rechecks_the_limits_if_they_were_lowered(stack):
    decision = approved(stack, 80)
    tighter_single = Gate(stack.presence, stack.breaker, 50, 250)
    with pytest.raises(SpendRefusedError) as info:
        tighter_single.spend(decision.id)
    assert info.value.reason is Reason.SINGLE_LIMIT
    tighter_daily = Gate(stack.presence, stack.breaker, 100, 70)
    with pytest.raises(SpendRefusedError) as info:
        tighter_daily.spend(decision.id)
    assert info.value.reason is Reason.DAILY_LIMIT


def test_spend_fails_closed_when_the_store_goes_away(clock):
    flaky = FlakyStore(MemoryStore())
    presence = Presence(flaky, timedelta(hours=4), clock=clock)
    gate = Gate(presence, CircuitBreaker(flaky, 500, clock=clock), 100, 250)
    presence.checkin()
    decision = gate.check(10, "x")
    gate.approve(decision.id, "op-1")
    flaky.broken = True
    with pytest.raises(SpendRefusedError) as info:
        gate.spend(decision.id)
    assert info.value.reason is Reason.STORE_ERROR
    flaky.broken = False
    assert gate.get(decision.id).spent is False  # nothing was spent
    assert gate.spend(decision.id).spent


def test_spend_that_cannot_be_logged_does_not_happen(clock, tmp_path):
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=4), clock=clock)
    breaker = CircuitBreaker(store, 500, clock=clock)
    presence.checkin()
    good = Gate(presence, breaker, 100, 250)
    decision = good.check(10, "x")
    good.approve(decision.id, "op-1")
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="ascii")
    logged = Gate(presence, breaker, 100, 250, audit=AuditLog(blocker / "audit.jsonl"))
    with pytest.raises(SpendRefusedError) as info:
        logged.spend(decision.id)
    assert info.value.reason is Reason.STORE_ERROR
    assert good.get(decision.id).spent is False


# -- release -------------------------------------------------------------------------------------------------


def test_release_frees_the_reservation(stack):
    first = stack.gate.check(100, "a")
    stack.gate.check(100, "b")
    stack.gate.check(50, "c")
    assert stack.gate.check(100, "d").reason is Reason.DAILY_LIMIT
    released = stack.gate.release(first.id, "op-1")
    assert released.state is DecisionState.RELEASED and released.released_at == stack.clock()
    assert stack.gate.check(100, "d again").allowed


def test_release_works_on_an_approved_decision_too(stack):
    decision = approved(stack, 100)
    stack.gate.release(decision.id, "op-1")
    assert stack.gate.usage().reserved == 0


@pytest.mark.parametrize("make", ["spent", "released", "denied", "expired"])
def test_release_refusals(stack, make):
    if make == "spent":
        decision = approved(stack)
        stack.gate.spend(decision.id)
        expected = Reason.ALREADY_SPENT
    elif make == "released":
        decision = stack.gate.check(10, "x")
        stack.gate.release(decision.id, "op-1")
        expected = Reason.RELEASED
    elif make == "denied":
        decision = stack.gate.check(500, "x")
        expected = Reason.NOT_ALLOWED
    else:
        decision = stack.gate.check(10, "x")
        stack.clock.advance(HOUR + MICRO)
        expected = Reason.EXPIRED
    with pytest.raises(GateError) as info:
        stack.gate.release(decision.id, "op-1")
    assert info.value.reason is expected


def test_release_unknown_decision(stack):
    with pytest.raises(GateError) as info:
        stack.gate.release("nope", "op-1")
    assert info.value.reason is Reason.UNKNOWN_DECISION


# -- the daily budget over time ------------------------------------------------------------------------------


def fill_budget(stack):
    for amount in (100, 100, 50):
        decision = stack.gate.check(amount, "fill")
        stack.gate.approve(decision.id, "op-1")
        stack.gate.spend(decision.id)


def test_unspent_reservations_free_themselves_after_the_ttl(stack):
    for amount in (100, 100, 50):
        assert stack.gate.check(amount, "hold").allowed
    assert stack.gate.check(100, "x").reason is Reason.DAILY_LIMIT
    stack.clock.advance(HOUR + MICRO)
    assert stack.gate.usage().used == 0
    assert stack.gate.check(100, "x").allowed


def test_spent_money_counts_for_a_rolling_day_inclusive_at_the_edge(stack):
    fill_budget(stack)
    spent_at = stack.clock()
    stack.clock.advance(timedelta(hours=3))
    stack.presence.checkin("op-1")
    assert stack.gate.check(1, "x").reason is Reason.DAILY_LIMIT
    stack.clock.set(spent_at + timedelta(hours=24))
    stack.presence.checkin("op-1")
    assert stack.gate.check(1, "x").reason is Reason.DAILY_LIMIT  # exactly 24 h old still counts
    stack.clock.set(spent_at + timedelta(hours=24) + MICRO)
    assert stack.gate.check(1, "x").allowed


def test_spend_time_not_check_time_decides_when_it_stops_counting(stack):
    decision = stack.gate.check(100, "slow")
    stack.clock.advance(timedelta(minutes=50))
    stack.gate.approve(decision.id, "op-1")
    stack.gate.spend(decision.id)
    spent_at = stack.clock()
    stack.clock.set(spent_at + timedelta(hours=23, minutes=55))  # > 24 h after the check, < 24 h after the spend
    stack.presence.checkin("op-1")
    assert stack.gate.usage().spent == 100


def test_a_custom_daily_window(stack):
    short = Gate(stack.presence, stack.breaker, 100, 100, daily_window=timedelta(hours=2))
    decision = short.check(100, "x")
    short.approve(decision.id, "op-1")
    short.spend(decision.id)
    assert short.check(1, "y").reason is Reason.DAILY_LIMIT
    stack.clock.advance(timedelta(hours=2) + MICRO)
    stack.presence.checkin("op-1")
    assert short.check(1, "y").allowed


def test_old_decisions_are_pruned_from_the_store(stack):
    for _ in range(5):
        stack.gate.check(1, "old")
    stack.clock.advance(timedelta(hours=26))
    stack.presence.checkin("op-1")
    stack.gate.check(1, "new")
    assert len(stack.store.read()["gate"]["decisions"]) == 1


def test_only_the_latest_denials_are_kept_in_the_state_file(stack):
    for i in range(130):
        stack.gate.check(500, f"denied {i}")
    decisions = stack.store.read()["gate"]["decisions"]
    assert sum(1 for d in decisions.values() if d["outcome"] == "deny") == 100
    assert sum(1 for e in stack.audit.read() if e["event"] == "check") == 130  # the audit log keeps every one
    assert {d["purpose"] for d in decisions.values()} >= {"denied 129", "denied 30"}
    assert "denied 29" not in {d["purpose"] for d in decisions.values()}


def test_a_pruned_decision_is_unknown(stack):
    decision = approved(stack)
    stack.clock.advance(timedelta(hours=26))
    stack.presence.checkin("op-1")
    stack.gate.check(1, "trigger a prune")
    assert spend_refusal(stack, decision.id) is Reason.UNKNOWN_DECISION


# -- the audit trail -----------------------------------------------------------------------------------------


def events(stack):
    return [(r["event"], r.get("decision"), r.get("reason")) for r in stack.audit.read() if r["event"] != "checkin"]


def test_every_check_approve_spend_and_refusal_is_logged(stack):
    allow = stack.gate.check(10, "licence", requester="agent-7")
    deny = stack.gate.check(500, "too big")
    with pytest.raises(SpendRefusedError):
        stack.gate.spend(allow.id)
    with pytest.raises(ApprovalError):
        stack.gate.approve(allow.id, "agent-7")
    stack.gate.approve(allow.id, "op-1")
    stack.gate.spend(allow.id)
    with pytest.raises(SpendRefusedError):
        stack.gate.spend(allow.id)
    other = stack.gate.check(10, "other")
    stack.gate.release(other.id, "op-1")
    with pytest.raises(GateError):
        stack.gate.release(other.id, "op-1")
    assert events(stack) == [
        ("check", allow.id, None),
        ("check", deny.id, "single_limit"),
        ("spend_refused", allow.id, "not_approved"),
        ("approve_refused", allow.id, "self_approval"),
        ("approve", allow.id, None),
        ("spend", allow.id, None),
        ("spend_refused", allow.id, "already_spent"),
        ("check", other.id, None),
        ("release", other.id, None),
        ("release_refused", other.id, "released"),
    ]
    assert stack.audit.verify().ok


def test_audit_records_carry_the_facts(stack):
    decision = stack.gate.check("12.50", "licence", requester="agent-7")
    stack.gate.approve(decision.id, "op-1")
    stack.gate.spend(decision.id)
    by_event = {r["event"]: r for r in stack.audit.read()}
    assert by_event["check"]["amount"] == "12.50" and by_event["check"]["purpose"] == "licence"
    assert by_event["check"]["requester"] == "agent-7" and by_event["check"]["outcome"] == "allow"
    assert by_event["approve"]["approver"] == "op-1"
    assert by_event["spend"]["approver"] == "op-1" and by_event["spend"]["amount"] == "12.50"


def test_the_audit_log_is_valid_jsonl_with_one_object_per_line(stack, tmp_path):
    for i in range(10):
        stack.gate.check(5, f"item {i}")
    lines = (tmp_path / "audit.jsonl").read_text(encoding="ascii").splitlines()
    assert len(lines) == 11  # one check-in plus ten checks
    assert all(isinstance(json.loads(line), dict) for line in lines)
    assert [json.loads(line)["seq"] for line in lines] == list(range(1, 12))


def test_an_unaudited_gate_works_too(clock):
    store = MemoryStore()
    presence = Presence(store, timedelta(hours=4), clock=clock)
    gate = Gate(presence, CircuitBreaker(store, 500, clock=clock), 100, 250)
    presence.checkin()
    decision = gate.check(10, "x")
    gate.approve(decision.id, "op-1")
    assert gate.spend(decision.id).spent
