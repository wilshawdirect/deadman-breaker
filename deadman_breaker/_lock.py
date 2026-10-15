"""A cross-process exclusive lock on a sidecar file (advisory)."""

from __future__ import annotations

import os
import time
from pathlib import Path

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

O_BINARY = getattr(os, "O_BINARY", 0)  # Windows: do not translate newlines


class FileLock:
    """Exclusive lock on one byte of ``path``, polled until ``timeout`` seconds have passed.

    The lock only coordinates writers that use this class. It is advisory and may not work on some network
    file systems. ``error`` is the exception type raised when the lock cannot be taken.
    """

    def __init__(self, path: Path, *, timeout: float, error: type[Exception]) -> None:
        self.path = path
        self.timeout = timeout
        self.error = error
        self._fd = -1

    def __enter__(self) -> FileLock:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT | O_BINARY, 0o600)
        except OSError as exc:
            raise self.error(f"cannot open lock file {self.path}: {exc}") from exc
        deadline = time.monotonic() + self.timeout
        delay = 0.0005
        while True:
            try:
                self._try_lock()
                return self
            except OSError as exc:
                if time.monotonic() > deadline:
                    os.close(self._fd)
                    self._fd = -1
                    raise self.error(f"could not lock {self.path} within {self.timeout:g}s: {exc}") from exc
                time.sleep(delay)
                delay = min(delay * 2, 0.005)

    def _try_lock(self) -> None:
        if fcntl is not None:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:  # pragma: no cover - exercised on Windows only
            os.lseek(self._fd, 0, os.SEEK_SET)
            msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
        # else: no locking primitive on this platform; single-process safety only

    def __exit__(self, *exc_info: object) -> None:
        try:
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - exercised on Windows only
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.close(self._fd)
            self._fd = -1
