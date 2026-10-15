from datetime import UTC, datetime
from typing import Any

from deadman_breaker import StoreError


class BrokenStore:
    """A store that is always unavailable."""

    def read(self) -> dict[str, Any]:
        raise StoreError("disk on fire")

    def mutate(self, fn):
        raise StoreError("disk on fire")


class FlakyStore:
    """Wraps a real store; raises StoreError from every call while ``broken`` is set."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.broken = False

    def read(self) -> dict[str, Any]:
        if self.broken:
            raise StoreError("flaky store is down")
        return self.inner.read()

    def mutate(self, fn):
        if self.broken:
            raise StoreError("flaky store is down")
        return self.inner.mutate(fn)


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")
