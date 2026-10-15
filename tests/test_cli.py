import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deadman_breaker import CircuitBreaker, JsonFileStore, Presence, __version__
from deadman_breaker.cli import main

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def state(tmp_path, monkeypatch):
    for name in ("DEADMAN_STORE", "DEADMAN_AUDIT", "DEADMAN_WINDOW", "DEADMAN_THRESHOLD", "DEADMAN_BREAKER_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "guard.json"


def run(capsys, state, *args):
    code = main(["--store", str(state), *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def trip(state):
    CircuitBreaker(JsonFileStore(state), 100, timedelta(days=7)).record(-100)


# -- status --------------------------------------------------------------------------------------------------


def test_status_before_anyone_has_checked_in_is_not_clear(capsys, state):
    code, out, _ = run(capsys, state, "status")
    assert code == 1
    assert "ABSENT" in out and "NOT CLEAR" in out and "never checked in" in out


def test_checkin_then_status_is_clear(capsys, state):
    code, out, _ = run(capsys, state, "checkin", "--by", "op-1")
    assert code == 0 and "checked in" in out
    code, out, _ = run(capsys, state, "status")
    assert code == 0
    assert "PRESENT" in out and "CLOSED" in out and "CLEAR" in out and "NOT CLEAR" not in out


def test_the_default_identity_is_operator(capsys, state):
    run(capsys, state, "checkin")
    _, out, _ = run(capsys, state, "status", "--json")
    assert json.loads(out)["presence"]["checked_in_by"] == "operator"


def test_status_json(capsys, state):
    run(capsys, state, "checkin", "--by", "op-1")
    code, out, _ = run(capsys, state, "status", "--json", "--threshold", "100")
    payload = json.loads(out)
    assert code == 0 and payload["clear"] is True
    assert payload["presence"]["present"] is True and payload["presence"]["code"] == "ok"
    assert payload["presence"]["window_seconds"] == 3600.0
    assert payload["breaker"]["state"] == "closed" and payload["breaker"]["threshold"] == "100"


def test_status_json_when_absent(capsys, state):
    code, out, _ = run(capsys, state, "status", "--json")
    payload = json.loads(out)
    assert code == 1 and payload["clear"] is False and payload["presence"]["code"] == "never_checked_in"


def test_an_old_checkin_reads_as_absent(capsys, state):
    stale = datetime.now(UTC) - timedelta(hours=2)
    Presence(JsonFileStore(state), timedelta(hours=1), clock=lambda: stale).checkin("op-1")
    code, out, _ = run(capsys, state, "status")  # default window: one hour
    assert code == 1 and "ABSENT" in out and "longer than" in out
    code, _, _ = run(capsys, state, "status", "--window", "3h")
    assert code == 0


def test_status_shows_a_latched_breaker_even_without_a_threshold(capsys, state):
    run(capsys, state, "checkin")
    trip(state)
    code, out, _ = run(capsys, state, "status")
    assert code == 1 and "TRIPPED" in out and "state only" in out


def test_status_with_a_threshold_trips_and_reports(capsys, state):
    run(capsys, state, "checkin")
    CircuitBreaker(JsonFileStore(state), 10_000, timedelta(days=7)).record(-100)  # recorded under a looser limit
    code, out, _ = run(capsys, state, "status", "--threshold", "100")
    assert code == 1 and "TRIPPED" in out and "of threshold 100" in out
    assert JsonFileStore(state).read()["breaker"]["state"] == "tripped"  # evaluation latched it


def test_options_work_before_or_after_the_command(capsys, state):
    assert main(["--store", str(state), "checkin"]) == 0
    assert main(["checkin", "--store", str(state)]) == 0
    assert main(["status", "--store", str(state), "--window", "2h"]) == 0
    capsys.readouterr()


def test_environment_variables_supply_defaults(capsys, state, monkeypatch):
    monkeypatch.setenv("DEADMAN_STORE", str(state))
    monkeypatch.setenv("DEADMAN_WINDOW", "2h")
    monkeypatch.setenv("DEADMAN_THRESHOLD", "100")
    assert main(["checkin", "--by", "op-1"]) == 0
    capsys.readouterr()
    assert main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["presence"]["window_seconds"] == 7200.0 and payload["breaker"]["threshold"] == "100"


def test_a_flag_beats_the_environment(capsys, state, monkeypatch):
    monkeypatch.setenv("DEADMAN_WINDOW", "2h")
    main(["--store", str(state), "checkin"])
    capsys.readouterr()
    main(["--store", str(state), "--window", "30m", "status", "--json"])
    assert json.loads(capsys.readouterr().out)["presence"]["window_seconds"] == 1800.0


def test_the_audit_log_defaults_to_a_sibling_of_the_store(capsys, state):
    run(capsys, state, "checkin")
    assert (state.parent / "guard.audit.jsonl").exists()


def test_status_is_read_only(capsys, state):
    run(capsys, state, "status")
    assert not state.exists() and not (state.parent / "guard.audit.jsonl").exists()


# -- failing closed ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", [["status"], ["status", "--json"], ["status", "--threshold", "100"]])
def test_a_corrupt_store_makes_status_exit_3_and_never_clear(capsys, state, command):
    state.write_text("{ not json", encoding="ascii")
    code, out, _ = run(capsys, state, *command)
    assert code == 3
    assert "corrupt" in out
    assert ("NOT CLEAR" in out) or (json.loads(out)["clear"] is False)


def test_a_corrupt_store_makes_checkin_fail_closed(capsys, state):
    state.write_text("{ not json", encoding="ascii")
    code, _, err = run(capsys, state, "checkin")
    assert code == 3 and "FAIL CLOSED" in err
    assert state.read_text(encoding="ascii") == "{ not json"


def test_a_corrupt_store_blocks_reset_commands(capsys, state):
    state.write_text("[]", encoding="ascii")
    assert run(capsys, state, "reset-request", "--by", "op-a")[0] == 3
    assert run(capsys, state, "reset-confirm", "--by", "op-b", "--code", "ABCD-EFGH")[0] == 3
    assert state.read_text(encoding="ascii") == "[]"


# -- reset ---------------------------------------------------------------------------------------------------


def test_reset_request_when_nothing_is_tripped(capsys, state):
    code, _, err = run(capsys, state, "reset-request", "--by", "op-a")
    assert code == 1 and "not_tripped" in err


def test_the_two_step_reset_flow(capsys, state):
    run(capsys, state, "checkin")
    trip(state)
    assert run(capsys, state, "status")[0] == 1

    code, out, _ = run(capsys, state, "reset-request", "--by", "op-a")
    assert code == 0
    code_line = next(line for line in out.splitlines() if line.startswith("reset code:"))
    reset_code = code_line.split(":", 1)[1].strip()
    assert len(reset_code) == 9 and reset_code[4] == "-"

    code, _, err = run(capsys, state, "reset-confirm", "--by", "op-b", "--code", "WRONG-000")
    assert code == 1 and "bad_code" in err
    assert run(capsys, state, "status")[0] == 1

    code, out, _ = run(capsys, state, "reset-confirm", "--by", "op-b", "--code", reset_code.lower())
    assert code == 0 and "closed" in out
    assert run(capsys, state, "status")[0] == 0


def test_distinct_people_flag(capsys, state):
    trip(state)
    _, out, _ = run(capsys, state, "reset-request", "--by", "op-a", "--distinct-people")
    reset_code = out.splitlines()[0].split(":", 1)[1].strip()
    code, _, err = run(capsys, state, "reset-confirm", "--by", "OP-A", "--code", reset_code, "--distinct-people")
    assert code == 1 and "same_person" in err
    code, _, _ = run(capsys, state, "reset-confirm", "--by", "op-b", "--code", reset_code, "--distinct-people")
    assert code == 0


def test_reset_commands_require_an_identity(capsys, state):
    with pytest.raises(SystemExit) as info:
        main(["--store", str(state), "reset-request"])
    assert info.value.code == 2
    capsys.readouterr()


# -- usage errors --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["--window", "soon", "status"],
        ["--window", "0s", "status"],
        ["--threshold", "abc", "status"],
        ["--threshold", "0", "status"],
        ["--breaker-window", "x", "status"],
    ],
)
def test_bad_settings_exit_2(capsys, state, args):
    code = main(["--store", str(state), *args])
    assert code == 2
    assert "error:" in capsys.readouterr().err


def test_a_bad_identity_exits_2(capsys, state):
    code, _, err = run(capsys, state, "checkin", "--by", "")
    assert code == 2 and "error:" in err


def test_no_command_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as info:
        main([])
    assert info.value.code == 2
    capsys.readouterr()


def test_unknown_command_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as info:
        main(["launch"])
    assert info.value.code == 2
    capsys.readouterr()


def test_version(capsys):
    with pytest.raises(SystemExit) as info:
        main(["--version"])
    assert info.value.code == 0
    assert __version__ in capsys.readouterr().out


# -- audit command -------------------------------------------------------------------------------------------


def test_audit_tail_and_verify(capsys, state):
    for _ in range(3):
        run(capsys, state, "checkin")
    code, out, _ = run(capsys, state, "audit", "--tail", "2")
    lines = out.strip().splitlines()
    assert code == 0 and len(lines) == 2
    assert [json.loads(line)["seq"] for line in lines] == [2, 3]
    code, out, _ = run(capsys, state, "audit", "--verify")
    assert code == 0 and "3 records" in out and "intact" in out


def test_audit_verify_reports_tampering(capsys, state):
    for _ in range(3):
        run(capsys, state, "checkin")
    log = state.parent / "guard.audit.jsonl"
    lines = log.read_bytes().split(b"\n")
    del lines[1]
    log.write_bytes(b"\n".join(lines))
    code, _, err = run(capsys, state, "audit", "--verify")
    assert code == 1 and "NOT OK" in err and "line 2" in err


def test_audit_with_no_log_yet(capsys, state):
    code, out, _ = run(capsys, state, "audit")
    assert code == 0 and out == ""
    code, out, _ = run(capsys, state, "audit", "--verify")
    assert code == 0 and "0 records" in out


@pytest.mark.parametrize("tail", ["0", "-1", "x"])
def test_audit_tail_must_be_a_positive_integer(capsys, state, tail):
    with pytest.raises(SystemExit) as info:
        main(["--store", str(state), "audit", "--tail", tail])
    assert info.value.code == 2
    capsys.readouterr()


def test_the_cli_logs_checkins_and_reset_steps(capsys, state):
    run(capsys, state, "checkin", "--by", "op-1")
    trip(state)
    _, out, _ = run(capsys, state, "reset-request", "--by", "op-a")
    reset_code = out.splitlines()[0].split(":", 1)[1].strip()
    run(capsys, state, "reset-confirm", "--by", "op-b", "--code", reset_code)
    _, out, _ = run(capsys, state, "audit")
    events = [json.loads(line)["event"] for line in out.strip().splitlines()]
    assert events == ["checkin", "reset_requested", "reset_confirmed"]
    assert reset_code not in (state.parent / "guard.audit.jsonl").read_text(encoding="ascii")


# -- a real process ------------------------------------------------------------------------------------------


def run_module(*args, cwd):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    for name in ("DEADMAN_STORE", "DEADMAN_AUDIT", "DEADMAN_WINDOW", "DEADMAN_THRESHOLD", "DEADMAN_BREAKER_WINDOW"):
        env.pop(name, None)
    return subprocess.run(
        [sys.executable, "-m", "deadman_breaker", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60
    )


def test_python_dash_m_smoke(tmp_path):
    helped = run_module("--help", cwd=tmp_path)
    assert helped.returncode == 0 and "status" in helped.stdout and "reset-confirm" in helped.stdout

    before = run_module("status", cwd=tmp_path)
    assert before.returncode == 1 and "NOT CLEAR" in before.stdout

    assert run_module("checkin", "--by", "op-1", cwd=tmp_path).returncode == 0
    after = run_module("status", cwd=tmp_path)
    assert after.returncode == 0 and "CLEAR" in after.stdout
    assert (tmp_path / "deadman.json").exists() and (tmp_path / "deadman.audit.jsonl").exists()


def test_a_second_process_sees_the_latched_breaker(tmp_path):
    state = tmp_path / "deadman.json"
    CircuitBreaker(JsonFileStore(state), 100, timedelta(days=7)).record(-100)
    assert run_module("checkin", cwd=tmp_path).returncode == 0
    proc = run_module("status", "--threshold", "100", cwd=tmp_path)
    assert proc.returncode == 1 and "TRIPPED" in proc.stdout


def test_a_corrupt_store_exits_3_in_a_real_process(tmp_path):
    (tmp_path / "deadman.json").write_text("garbage", encoding="ascii")
    proc = run_module("status", cwd=tmp_path)
    assert proc.returncode == 3 and "corrupt" in proc.stdout
