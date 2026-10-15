import hashlib
import json
import multiprocessing
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum

import pytest
from _workers import append_many

from deadman_breaker import AuditError, AuditLog, ManualClock, StoreError
from deadman_breaker.audit import GENESIS


@pytest.fixture
def log(tmp_path):
    return AuditLog(tmp_path / "audit.jsonl", clock=ManualClock(), fsync=False)


def lines_of(log):
    return log.path.read_bytes().split(b"\n")[:-1]


def test_append_returns_the_record_and_numbers_it(log):
    first = log.append("hello", n=1)
    second = log.append("world", n=2)
    assert (first["seq"], second["seq"]) == (1, 2)
    assert first["event"] == "hello" and first["n"] == 1
    assert first["ts"] == "2030-01-01T00:00:00.000000+00:00"
    assert first["prev"] == GENESIS


def test_each_record_hashes_the_line_before_it(log):
    log.append("a")
    log.append("b")
    log.append("c")
    raw = lines_of(log)
    records = [json.loads(line) for line in raw]
    assert records[1]["prev"] == hashlib.sha256(raw[0]).hexdigest()
    assert records[2]["prev"] == hashlib.sha256(raw[1]).hexdigest()


def test_the_file_is_one_ascii_json_object_per_line(log):
    log.append("note", text="caf\u00e9 \u2713", nested={"k": [1, 2]})
    raw = log.path.read_bytes()
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1 and b"\r" not in raw
    assert all(byte < 128 for byte in raw)
    assert json.loads(raw)["text"] == "caf\u00e9 \u2713"


class Colour(Enum):
    RED = "red"


def test_values_are_serialised_sensibly(log):
    record = log.append(
        "types",
        amount=Decimal("12.50"),
        when=datetime(2031, 2, 3, 4, 5, 6, tzinfo=UTC),
        span=timedelta(minutes=2),
        colour=Colour.RED,
        flag=True,
        nothing=None,
    )
    assert record["amount"] == "12.50"
    assert record["when"] == "2031-02-03T04:05:06.000000+00:00"
    assert record["span"] == 120.0
    assert record["colour"] == "red" and record["flag"] is True and record["nothing"] is None


def test_unserialisable_values_are_refused_and_nothing_is_written(log):
    log.append("ok")
    with pytest.raises(TypeError):
        log.append("bad", thing=object())
    assert len(lines_of(log)) == 1


@pytest.mark.parametrize("field", ["seq", "ts", "event", "prev"])
def test_reserved_field_names_are_refused(log, field):
    with pytest.raises(ValueError):
        log.append("x", **{field: 1})


@pytest.mark.parametrize("event", ["", "Has Space", "UPPER", "x" * 65, "new\nline", "caf\u00e9", None, 5])
def test_event_names_are_validated(log, event):
    with pytest.raises(ValueError):
        log.append(event)


def test_event_names_may_use_dots_dashes_and_underscores(log):
    assert log.append("a.b-c_d9")["event"] == "a.b-c_d9"


def test_oversized_records_are_refused_and_nothing_is_written(log):
    log.append("ok")
    with pytest.raises(ValueError):
        log.append("big", blob="x" * 70_000)
    assert len(lines_of(log)) == 1
    assert log.append("after")["seq"] == 2


def test_read_yields_records_in_order(log):
    for i in range(5):
        log.append("tick", i=i)
    assert [r["i"] for r in log.read()] == [0, 1, 2, 3, 4]


def test_a_missing_log_reads_as_empty_and_verifies(tmp_path):
    log = AuditLog(tmp_path / "nothing.jsonl")
    assert list(log.read()) == []
    report = log.verify()
    assert report.ok and report.records == 0 and report.problems == ()


def test_a_sidecar_lock_file_is_used(log):
    log.append("x")
    assert (log.path.parent / "audit.jsonl.lock").exists()


def test_parent_directories_are_created(tmp_path):
    log = AuditLog(tmp_path / "a" / "b" / "audit.jsonl", fsync=False)
    log.append("x")
    assert log.path.exists()


def test_fsync_mode_works_too(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl", fsync=True)
    log.append("x")
    assert log.verify().ok


def test_the_default_clock_is_real_time(tmp_path):
    record = AuditLog(tmp_path / "audit.jsonl", fsync=False).append("x")
    assert abs((datetime.now(UTC) - datetime.fromisoformat(record["ts"])).total_seconds()) < 5


# -- verification --------------------------------------------------------------------------------------------


def test_an_untouched_log_verifies(log):
    for i in range(20):
        log.append("tick", i=i)
    report = log.verify()
    assert report.ok and report.records == 20 and report.problems == ()


def test_editing_a_line_is_detected(log):
    for i in range(4):
        log.append("tick", i=i)
    raw = lines_of(log)
    raw[1] = raw[1].replace(b'"i":1', b'"i":9')
    log.path.write_bytes(b"\n".join(raw) + b"\n")
    report = log.verify()
    assert not report.ok and any("line 3" in p for p in report.problems)


def test_deleting_a_line_is_detected(log):
    for i in range(4):
        log.append("tick", i=i)
    raw = lines_of(log)
    del raw[1]
    log.path.write_bytes(b"\n".join(raw) + b"\n")
    report = log.verify()
    assert not report.ok and any("seq" in p for p in report.problems)


def test_reordering_lines_is_detected(log):
    for i in range(4):
        log.append("tick", i=i)
    raw = lines_of(log)
    raw[1], raw[2] = raw[2], raw[1]
    log.path.write_bytes(b"\n".join(raw) + b"\n")
    assert not log.verify().ok


def test_deleting_the_first_line_is_detected(log):
    for i in range(3):
        log.append("tick", i=i)
    raw = lines_of(log)
    log.path.write_bytes(b"\n".join(raw[1:]) + b"\n")
    assert not log.verify().ok


def test_truncating_the_tail_cannot_be_detected_without_an_outside_anchor(log):
    # Documented limit: the chain proves what is there is intact, not that nothing was cut off the end.
    for i in range(4):
        log.append("tick", i=i)
    raw = lines_of(log)
    log.path.write_bytes(b"\n".join(raw[:2]) + b"\n")
    report = log.verify()
    assert report.ok and report.records == 2


def test_a_torn_last_line_is_kept_and_the_chain_continues(log):
    log.append("a")
    log.append("b")
    with open(log.path, "ab") as handle:
        handle.write(b'{"seq":3,"ts":"2030')  # a crash mid-write: no closing, no newline
    resumed = log.append("c")
    assert resumed["seq"] == 3  # continues after the last intact record
    report = log.verify()
    assert not report.ok and len(report.problems) == 1 and "not a JSON object" in report.problems[0]
    corrupt = [r for r in log.read() if r.get("corrupt")]
    assert len(corrupt) == 1 and corrupt[0]["line_no"] == 3
    assert log.append("d")["seq"] == 4


def test_garbage_lines_are_reported_not_skipped(log):
    log.append("a")
    with open(log.path, "ab") as handle:
        handle.write(b"not json at all\n[1,2]\n\xff\xfe\n")
    records = list(log.read())
    assert len(records) == 4 and sum(1 for r in records if r.get("corrupt")) == 3
    assert not log.verify().ok


def test_blank_lines_are_ignored(log):
    log.append("a")
    with open(log.path, "ab") as handle:
        handle.write(b"\n\n")
    assert log.append("b")["seq"] == 2
    assert len(list(log.read())) == 2


def test_very_long_lines_cross_the_tail_read_chunk_boundary(log):
    log.append("big", blob="x" * 20_000)
    second = log.append("next")
    raw = lines_of(log)
    assert second["prev"] == hashlib.sha256(raw[0]).hexdigest() and second["seq"] == 2
    assert log.verify().ok


def test_a_log_without_a_trailing_newline_is_handled(log):
    log.append("a")
    log.path.write_bytes(log.path.read_bytes().rstrip(b"\n"))
    assert log.append("b")["seq"] == 2
    assert len(lines_of(log)) == 2 and log.verify().ok  # the missing newline is supplied, the chain is intact


# -- failures ------------------------------------------------------------------------------------------------


def test_an_unwritable_location_raises_audit_error(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="ascii")
    with pytest.raises(AuditError):
        AuditLog(blocker / "audit.jsonl").append("x")


def test_a_directory_in_place_of_the_log_raises_audit_error(tmp_path):
    log = AuditLog(tmp_path)
    with pytest.raises(AuditError):
        log.append("x")
    with pytest.raises(AuditError):
        list(log.read())
    assert not log.verify().ok


def test_audit_error_is_a_store_error():
    assert issubclass(AuditError, StoreError)


# -- concurrent writers --------------------------------------------------------------------------------------


def assert_intact(path, procs, per_proc):
    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    lines = raw.split(b"\n")[:-1]
    assert len(lines) == procs * per_proc
    records = [json.loads(line) for line in lines]  # every line is valid JSON
    assert [r["seq"] for r in records] == list(range(1, procs * per_proc + 1))
    by_tag: dict[str, list[int]] = {}
    for record in records:
        by_tag.setdefault(record["tag"], []).append(record["i"])
    assert sorted(by_tag) == [f"p{n}" for n in range(procs)]
    assert all(seq == list(range(per_proc)) for seq in by_tag.values())  # nothing lost, per-writer order kept
    report = AuditLog(path).verify()
    assert report.ok, report.problems[:3]


def test_four_processes_appending_200_records_each_corrupt_nothing(tmp_path):
    path = tmp_path / "shared.jsonl"
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=append_many, args=(str(path), f"p{n}", 200)) for n in range(4)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=300)
        assert proc.exitcode == 0
    assert_intact(path, 4, 200)


def test_threads_appending_through_separate_objects_corrupt_nothing(tmp_path):
    path = tmp_path / "shared.jsonl"
    errors: list[Exception] = []

    def work(tag):
        try:
            append_many(str(path), tag, 60)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(f"p{n}",)) for n in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert_intact(path, 5, 60)
