import multiprocessing
from datetime import timedelta

from _workers import spam_checks

from deadman_breaker import CircuitBreaker, DecisionState, Gate, JsonFileStore, Presence


def test_the_daily_limit_holds_when_several_processes_ask_at_once(tmp_path):
    path = tmp_path / "state.json"
    ctx = multiprocessing.get_context("spawn")
    markers = [tmp_path / f"allowed{n}.txt" for n in range(4)]
    procs = [ctx.Process(target=spam_checks, args=(str(path), 20, str(marker))) for marker in markers]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=300)
        assert proc.exitcode == 0
    allowed = sum(int(marker.read_text(encoding="ascii")) for marker in markers)
    assert allowed == 25  # 80 asks of 10 against a daily limit of 250: exactly 25 win, no matter the interleaving

    store = JsonFileStore(path)
    presence = Presence(store, timedelta(hours=1))
    gate = Gate(presence, CircuitBreaker(store, 100_000), max_single=100, max_daily=250)
    assert gate.usage().reserved == 250
    decisions = store.read()["gate"]["decisions"]
    assert sum(1 for d in decisions.values() if d["outcome"] == "allow") == 25
    assert sum(1 for d in decisions.values() if d["reason"] == "daily_limit") == 55
    some_id = next(i for i, d in decisions.items() if d["outcome"] == "allow")
    assert gate.get(some_id).state is DecisionState.PENDING
