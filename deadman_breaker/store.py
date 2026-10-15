"""State stores.

A store holds one JSON document (a dict). Presence, the breaker and the gate each keep their own section in it.
The contract is two methods:

* ``read()`` returns a private copy of the document, or raises :class:`StoreError`.
* ``mutate(fn)`` runs ``fn(doc)`` on the freshest document while holding an exclusive lock, and saves the result
  atomically. If ``fn`` raises, nothing is saved. Whatever ``fn`` returns is returned.

Anything that goes wrong (unreadable file, invalid JSON, wrong schema, lock timeout, failed write) is a
:class:`StoreError`, and every guard in this package turns a ``StoreError`` into "deny".
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol, TypeVar

from ._lock import O_BINARY, FileLock
from .errors import StoreError

SCHEMA = 1
T = TypeVar("T")


class Store(Protocol):
    def read(self) -> dict[str, Any]: ...

    def mutate(self, fn: Callable[[dict[str, Any]], T]) -> T: ...


def _fresh() -> dict[str, Any]:
    return {"schema": SCHEMA}


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number in store: {name}")


def _validate(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise StoreError("store is corrupt: the top level is not a JSON object")
    schema = doc.get("schema")
    if type(schema) is not int or schema != SCHEMA:  # not bool (True == 1) and not float (1.0 == 1)
        raise StoreError(f"store has an unsupported schema: {schema!r} (expected {SCHEMA})")
    return doc


class MemoryStore:
    """In-process store for tests and short-lived tools. Thread-safe, transactional, not persistent."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self._doc: dict[str, Any] = _fresh() if initial is None else _validate(self._copy(initial))
        self._lock = threading.RLock()

    @staticmethod
    def _copy(doc: dict[str, Any]) -> dict[str, Any]:
        # a JSON round trip, so anything that would not survive a file store fails here too
        return json.loads(json.dumps(doc, allow_nan=False))

    def read(self) -> dict[str, Any]:
        with self._lock:
            return self._copy(self._doc)

    def mutate(self, fn: Callable[[dict[str, Any]], T]) -> T:
        with self._lock:
            work = self._copy(self._doc)
            result = fn(work)
            if work != self._doc:
                self._doc = self._copy(work)
            return result


class JsonFileStore:
    """One JSON file, written atomically (temp file, fsync, replace) under a cross-process lock.

    * A missing file is a fresh, empty document (the first run) when ``create=True`` (the default). With
      ``create=False`` a missing file is a :class:`StoreError` instead, so a deleted state file fails closed
      rather than silently forgetting a tripped breaker; create it once, deliberately, with :meth:`initialize`.
    * An empty file, invalid JSON, a non-object, an unknown ``schema`` or non-finite numbers are
      :class:`StoreError`, so a damaged store never reads as "all clear".
    * Reads take the same lock as writes, so a reader never sees a half-replaced file on Windows.
    * The lock is a ``<file>.lock`` sidecar and is advisory: it coordinates users of this class only.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        create: bool = True,
        lock_timeout: float = 10.0,
        fsync: bool = True,
    ) -> None:
        self.path = Path(path)
        self._create = create
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        self._timeout = lock_timeout
        self._fsync = fsync
        self._thread_lock = threading.Lock()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._thread_lock, FileLock(self._lock_path, timeout=self._timeout, error=StoreError):
            yield

    def _exists(self) -> bool:
        try:
            os.stat(self.path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StoreError(f"cannot access store {self.path}: {exc}") from exc
        return True

    def _missing(self) -> dict[str, Any]:
        if not self._create:
            raise StoreError(
                f"store {self.path} does not exist and create=False; create it once with initialize() "
                "(a missing file would otherwise forget a tripped breaker)"
            )
        return _fresh()

    def _load(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return self._missing()
        except OSError as exc:
            raise StoreError(f"cannot read store {self.path}: {exc}") from exc
        if not raw.strip():
            raise StoreError(f"store {self.path} is empty (a truncated write?)")
        try:
            doc = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
        except (ValueError, RecursionError) as exc:  # UnicodeDecodeError is a ValueError
            raise StoreError(f"store {self.path} is corrupt: {exc}") from exc
        return _validate(doc)

    def read(self) -> dict[str, Any]:
        if not self._exists():
            return self._missing()
        with self._guard():
            return self._load()

    def initialize(self) -> bool:
        """Create the state file (an empty document) if it does not exist. True if created, False if it existed.

        An existing file is validated, not touched. This is the one deliberate way to start a ``create=False`` store.
        """
        with self._guard():
            if self._exists():
                self._load()
                return False
            self._write(_fresh())
            return True

    def mutate(self, fn: Callable[[dict[str, Any]], T]) -> T:
        with self._guard():
            doc = self._load()
            before = copy.deepcopy(doc)
            result = fn(doc)
            if doc != before:
                self._write(doc)
            return result

    def _write(self, doc: dict[str, Any]) -> None:
        data = (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY, 0o600)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
                if self._fsync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            self._replace(tmp)
        except OSError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise StoreError(f"cannot write store {self.path}: {exc}") from exc

    def _replace(self, tmp: Path) -> None:
        # On Windows the target can be briefly held open by an indexer or scanner; retry a few times.
        for attempt in range(50):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                if attempt == 49:
                    raise
                time.sleep(0.01)
