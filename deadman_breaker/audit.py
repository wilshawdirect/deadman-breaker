"""Append-only JSONL audit log with a hash chain.

* One JSON object per line, ASCII only (non-ASCII is ``\\u``-escaped), so no tool can split a record wrongly.
* Records are only ever appended; this class has no edit or delete.
* Appends are serialised with a cross-process file lock on a ``<log>.lock`` sidecar, so several processes can
  append to one log without interleaving or losing records.
* Every record carries ``seq`` (1, 2, 3 ...), ``prev`` (the SHA-256 of the previous line) and ``hash`` (the SHA-256
  of the record's own canonical content, ``prev`` included). A deleted, inserted, reordered or edited record, the
  last one included, is detectable with :meth:`AuditLog.verify`.
* A torn last line (a crash mid-write) is kept as its own line; the next record starts on a fresh line and its
  ``prev`` hashes the torn bytes, so :meth:`verify` reports exactly one corrupt line and the chain continues.

Append-only here is a property of this code, not of the file system, and the chain is tamper-evident, not
tamper-proof: whoever can rewrite the whole file can recompute every hash, and cutting records off the end (or
deleting the file) leaves a valid shorter chain. To catch those, keep an anchor, the ``seq`` and ``hash`` of a
recent record, somewhere the guarded process cannot write, and pass it to ``verify(expect_seq=, expect_hash=)``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from ._lock import O_BINARY, FileLock
from .clock import Clock, read_clock, to_iso, utc_now
from .errors import AuditError

GENESIS = "0" * 64
MAX_RECORD_BYTES = 64 * 1024
_RESERVED = frozenset({"seq", "ts", "event", "prev", "hash"})
_EVENT = re.compile(r"[a-z0-9_.-]{1,64}")
_CHUNK = 4096


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return to_iso(value)
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def _record_hash(body: dict[str, Any]) -> str:
    """SHA-256 of a record's canonical JSON (sorted keys, no spaces), the ``hash`` field itself excluded."""
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class VerifyReport:
    """The result of :meth:`AuditLog.verify`. ``last_seq`` / ``last_hash`` are the anchor to keep elsewhere.

    ``error`` is set (and ``ok`` is False) when the log could not be read at all, which is not the same as a log
    that was read and found damaged.
    """

    ok: bool
    records: int
    problems: tuple[str, ...]
    last_seq: int = 0
    last_hash: str | None = None
    error: str | None = None


class AuditLog:
    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock: Clock | None = None,
        fsync: bool = True,
        lock_timeout: float = 10.0,
    ) -> None:
        self.path = Path(path)
        self._clock = clock or utc_now
        self._fsync = fsync
        self._timeout = lock_timeout
        self._lock_path = self.path.with_name(self.path.name + ".lock")
        self._thread_lock = threading.Lock()

    # -- writing ------------------------------------------------------------------

    def append(self, event: str, /, **fields: Any) -> dict[str, Any]:
        """Append one record and return it. Raises :class:`AuditError` if it could not be written."""
        if not isinstance(event, str) or not _EVENT.fullmatch(event):
            raise ValueError(f"event must match {_EVENT.pattern}: {event!r}")
        clash = _RESERVED & fields.keys()
        if clash:
            raise ValueError(f"reserved field names: {sorted(clash)}")
        try:
            with self._thread_lock, FileLock(self._lock_path, timeout=self._timeout, error=AuditError):
                return self._append_locked(event, fields)
        except OSError as exc:
            raise AuditError(f"cannot append to audit log {self.path}: {exc}") from exc

    def _append_locked(self, event: str, fields: dict[str, Any]) -> dict[str, Any]:
        ts = to_iso(read_clock(self._clock))  # read under the lock, so timestamps never run backwards in the file
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT | O_BINARY, 0o600)
        try:
            prev_hash, prev_seq, prefix = GENESIS, 0, b""
            size = os.fstat(fd).st_size
            if size > 0:
                last, terminated = self._last_line(fd, size)
                prev_hash = hashlib.sha256(last).hexdigest()
                prev_seq = self._seq_of(last)
                if prev_seq is None:
                    prev_seq = self._scan_max_seq(fd)
                if not terminated:
                    prefix = b"\n"
            record: dict[str, Any] = {"seq": prev_seq + 1, "ts": ts, "event": event, **fields, "prev": prev_hash}
            body = json.dumps(record, ensure_ascii=True, separators=(",", ":"), default=_json_default, allow_nan=False)
            record["hash"] = _record_hash(json.loads(body))  # hash what a reader will see after parsing
            line = json.dumps(record, ensure_ascii=True, separators=(",", ":"), default=_json_default, allow_nan=False)
            payload = prefix + line.encode("ascii") + b"\n"
            if len(payload) > MAX_RECORD_BYTES:
                raise ValueError(f"audit record is larger than {MAX_RECORD_BYTES} bytes")
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view) :]
            if self._fsync:
                os.fsync(fd)
            return json.loads(line)
        finally:
            os.close(fd)

    @staticmethod
    def _last_line(fd: int, size: int) -> tuple[bytes, bool]:
        """The last non-empty line (without its newline) and whether the file ends with a newline."""
        pos = size
        buf = b""
        terminated = True
        first = True
        while pos > 0:
            step = min(_CHUNK, pos)
            pos -= step
            os.lseek(fd, pos, os.SEEK_SET)
            buf = os.read(fd, step) + buf
            if first:
                terminated = buf.endswith(b"\n")
                first = False
            stripped = buf.rstrip(b"\r\n")
            cut = stripped.rfind(b"\n")
            if cut != -1 or pos == 0:
                return stripped[cut + 1 :], terminated
        return b"", terminated

    @staticmethod
    def _seq_of(line: bytes) -> int | None:
        try:
            obj = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            return None
        seq = obj.get("seq") if isinstance(obj, dict) else None
        return seq if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0 else None

    def _scan_max_seq(self, fd: int) -> int:
        os.lseek(fd, 0, os.SEEK_SET)
        data = b""
        while chunk := os.read(fd, 1 << 20):
            data += chunk
        best = 0
        for raw in data.split(b"\n"):
            seq = self._seq_of(raw.strip())
            if seq is not None and seq > best:
                best = seq
        return best

    # -- reading ------------------------------------------------------------------

    def read(self) -> Iterator[dict[str, Any]]:
        """Yield every record. A line that is not a JSON object is yielded as
        ``{"corrupt": True, "line_no": n, "raw": "..."}`` rather than skipped."""
        try:
            with open(self.path, "rb") as handle:
                for number, raw in enumerate(handle, 1):
                    text = raw.strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text.decode("utf-8"))
                    except (ValueError, RecursionError):
                        obj = None
                    if isinstance(obj, dict):
                        yield obj
                    else:
                        yield {"corrupt": True, "line_no": number, "raw": text[:200].decode("utf-8", "replace")}
        except FileNotFoundError:
            return
        except OSError as exc:
            raise AuditError(f"cannot read audit log {self.path}: {exc}") from exc

    def verify(self, *, expect_seq: int | None = None, expect_hash: str | None = None) -> VerifyReport:
        """Check the log: contiguous ``seq`` from 1, each ``prev`` equal to the hash of the line before it, and each
        record's own ``hash`` equal to the hash of its content.

        Without an anchor this proves the log is internally consistent, not that nothing was cut off the end or that
        the whole file was not rewritten. Give it the ``seq`` (and ``hash``) of a record you saved elsewhere earlier:
        the record with that ``seq`` must still be there with that hash, which catches truncation, deletion of the
        file, and a rewrite of the anchored record or anything before it.
        """
        if expect_hash is not None and expect_seq is None:
            raise ValueError("expect_hash needs expect_seq")
        problems: list[str] = []
        records = 0
        prev_hash = GENESIS
        prev_seq = 0
        last_hash: str | None = None
        anchor_hash: str | None = None
        anchor_found = False
        try:
            with open(self.path, "rb") as handle:
                for number, raw in enumerate(handle, 1):
                    line = raw.rstrip(b"\r\n")
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8"))
                    except (ValueError, RecursionError):
                        obj = None
                    if not isinstance(obj, dict):
                        problems.append(f"line {number}: not a JSON object")
                    else:
                        records += 1
                        seq = obj.get("seq")
                        if seq != prev_seq + 1:
                            problems.append(f"line {number}: seq {seq!r}, expected {prev_seq + 1}")
                        if obj.get("prev") != prev_hash:
                            problems.append(f"line {number}: prev hash does not match the line before it")
                        own = obj.get("hash")
                        if own != _record_hash({k: v for k, v in obj.items() if k != "hash"}):
                            problems.append(f"line {number}: the record's own hash does not match its content")
                        if isinstance(seq, int) and not isinstance(seq, bool):
                            prev_seq = seq
                        last_hash = own if isinstance(own, str) else None
                        if expect_seq is not None and seq == expect_seq:
                            anchor_found, anchor_hash = True, last_hash
                    prev_hash = hashlib.sha256(line).hexdigest()
        except FileNotFoundError:
            if expect_seq is not None:
                problems.append("the audit log is missing")
            return VerifyReport(not problems, 0, tuple(problems))
        except OSError as exc:
            message = f"cannot read audit log: {exc}"
            return VerifyReport(False, records, (message,), prev_seq, last_hash, message)
        if expect_seq is not None:
            if not anchor_found:
                problems.append(f"the anchored record (seq {expect_seq}) is not in the log: truncated or replaced")
            elif expect_hash is not None and anchor_hash != expect_hash:
                problems.append(f"the anchored record (seq {expect_seq}) has a different hash than expected")
        return VerifyReport(not problems, records, tuple(problems), prev_seq, last_hash)
