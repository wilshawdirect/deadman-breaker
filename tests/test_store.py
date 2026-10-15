import json
import multiprocessing
import threading

import pytest
from _workers import bump_counter

from deadman_breaker import JsonFileStore, MemoryStore, StoreError


class Boom(Exception):
    pass


# -- MemoryStore ---------------------------------------------------------------------------------------------


def test_memory_store_starts_with_a_schema_only_document():
    assert MemoryStore().read() == {"schema": 1}


def test_memory_store_read_returns_a_private_copy():
    store = MemoryStore()
    store.mutate(lambda doc: doc.update(items=[1, 2]))
    snapshot = store.read()
    snapshot["items"].append(3)
    assert store.read()["items"] == [1, 2]


def test_memory_store_mutate_returns_the_function_result():
    assert MemoryStore().mutate(lambda doc: "result") == "result"


def test_memory_store_mutate_is_all_or_nothing():
    store = MemoryStore()
    store.mutate(lambda doc: doc.update(a=1))

    def fail(doc):
        doc["a"] = 2
        doc["b"] = 3
        raise Boom

    with pytest.raises(Boom):
        store.mutate(fail)
    assert store.read() == {"schema": 1, "a": 1}


def test_memory_store_rejects_unserialisable_data_like_a_file_store_would():
    store = MemoryStore()
    with pytest.raises(TypeError):
        store.mutate(lambda doc: doc.update(bad={1, 2}))
    assert store.read() == {"schema": 1}


def test_memory_store_validates_its_initial_document():
    with pytest.raises(StoreError):
        MemoryStore({"schema": 99})
    with pytest.raises(StoreError):
        MemoryStore({"no": "schema"})
    for bad in (True, 1.0, "1", None):
        with pytest.raises(StoreError):
            MemoryStore({"schema": bad})


def test_memory_store_is_thread_safe():
    store = MemoryStore()

    def work():
        for _ in range(200):
            store.mutate(lambda doc: doc.update(n=doc.get("n", 0) + 1))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert store.read()["n"] == 1600


# -- JsonFileStore -------------------------------------------------------------------------------------------


def test_file_store_missing_file_reads_as_fresh_and_is_not_created_by_reading(tmp_path):
    path = tmp_path / "sub" / "state.json"
    store = JsonFileStore(path)
    assert store.read() == {"schema": 1}
    assert not path.exists()
    assert not path.parent.exists()


def test_file_store_round_trip(tmp_path):
    store = JsonFileStore(tmp_path / "state.json")
    store.mutate(lambda doc: doc.update(hello="world", nested={"k": [1, 2]}))
    assert JsonFileStore(tmp_path / "state.json").read() == {
        "schema": 1,
        "hello": "world",
        "nested": {"k": [1, 2]},
    }


def test_file_store_creates_parent_directories_on_write(tmp_path):
    path = tmp_path / "a" / "b" / "state.json"
    JsonFileStore(path).mutate(lambda doc: doc.update(x=1))
    assert json.loads(path.read_text(encoding="utf-8"))["x"] == 1


def test_file_store_file_is_ascii_lf_json(tmp_path):
    path = tmp_path / "state.json"
    JsonFileStore(path).mutate(lambda doc: doc.update(text="caf\u00e9"))
    raw = path.read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    assert all(byte < 128 for byte in raw)
    assert json.loads(raw)["text"] == "caf\u00e9"


def test_file_store_leaves_no_temp_files_behind(tmp_path):
    store = JsonFileStore(tmp_path / "state.json")
    for i in range(5):
        store.mutate(lambda doc, i=i: doc.update(i=i))
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["state.json", "state.json.lock"]


def test_file_store_failed_mutation_writes_nothing(tmp_path):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    store.mutate(lambda doc: doc.update(a=1))
    before = path.read_bytes()

    def fail(doc):
        doc["a"] = 2
        raise Boom

    with pytest.raises(Boom):
        store.mutate(fail)
    assert path.read_bytes() == before


def test_file_store_unchanged_mutation_does_not_rewrite_or_create(tmp_path):
    path = tmp_path / "state.json"
    store = JsonFileStore(path)
    assert store.mutate(lambda doc: "noop") == "noop"
    assert not path.exists()
    store.mutate(lambda doc: doc.update(a=1))
    stat = path.stat()
    store.mutate(lambda doc: None)
    assert path.stat().st_mtime_ns == stat.st_mtime_ns


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"",
        b"   \n",
        b"[]",
        b'"text"',
        b"null",
        b'{"no_schema": true}',
        b'{"schema": 2}',
        b'{"schema": "1"}',
        b'{"schema": true}',
        b'{"schema": 1.0}',
        b'{"schema": null}',
        b'{"schema": 1, "x": NaN}',
        b'{"schema": 1, "x": Infinity}',
        b"\xff\xfe\x00\x00",
        b'{"schema": 1',
    ],
)
def test_file_store_corrupt_content_fails_closed_on_read_and_mutate(tmp_path, content):
    path = tmp_path / "state.json"
    path.write_bytes(content)
    store = JsonFileStore(path)
    with pytest.raises(StoreError):
        store.read()
    with pytest.raises(StoreError):
        store.mutate(lambda doc: doc.update(a=1))
    assert path.read_bytes() == content  # a damaged file is never overwritten


def test_file_store_accepts_a_byte_order_mark(tmp_path):
    path = tmp_path / "state.json"
    path.write_bytes(b"\xef\xbb\xbf" + b'{"schema": 1, "a": 1}')
    assert JsonFileStore(path).read()["a"] == 1


def test_file_store_path_that_is_a_directory_is_a_store_error(tmp_path):
    with pytest.raises(StoreError):
        JsonFileStore(tmp_path).read()


def test_file_store_unwritable_location_is_a_store_error(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="ascii")
    store = JsonFileStore(blocker / "state.json")
    with pytest.raises(StoreError):
        store.mutate(lambda doc: doc.update(a=1))


def test_file_store_lock_timeout_is_a_store_error(tmp_path):
    path = tmp_path / "state.json"
    holder = JsonFileStore(path)
    waiter = JsonFileStore(path, lock_timeout=0.2)
    entered = threading.Event()
    release = threading.Event()

    def hold(doc):
        entered.set()
        release.wait(5)

    thread = threading.Thread(target=lambda: holder.mutate(hold))
    thread.start()
    try:
        assert entered.wait(5)
        with pytest.raises(StoreError):
            waiter.mutate(lambda doc: doc.update(a=1))
    finally:
        release.set()
        thread.join()


def test_file_store_is_thread_safe(tmp_path):
    store = JsonFileStore(tmp_path / "state.json", fsync=False)

    def work():
        for _ in range(25):
            store.mutate(lambda doc: doc.update(n=doc.get("n", 0) + 1))

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert store.read()["n"] == 150


def test_file_store_read_modify_write_is_atomic_across_processes(tmp_path):
    path = tmp_path / "state.json"
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=bump_counter, args=(str(path), 40)) for _ in range(4)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=300)
        assert proc.exitcode == 0
    assert JsonFileStore(path).read()["n"] == 160
