"""Small pieces of runtime state shared by the HTTP handlers."""

from __future__ import annotations

from dataclasses import dataclass


class WaiterSlots:
    """Bounded count of playlist pulls that are currently blocked.

    Only requests that actually have to wait take a slot; a pull whose target
    is already available is answered without touching this counter. All
    mutations happen on the event-loop thread and are not interleaved with an
    ``await``, so a plain counter is sufficient.
    """

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self.limit = limit
        self._in_use = 0

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def available(self) -> int:
        return self.limit - self._in_use

    def try_acquire(self) -> bool:
        if self._in_use >= self.limit:
            return False
        self._in_use += 1
        return True

    def release(self) -> None:
        if self._in_use <= 0:  # pragma: no cover - defensive
            raise RuntimeError("waiter slot released more often than acquired")
        self._in_use -= 1


@dataclass
class WaitMetrics:
    waits_started: int = 0
    waits_ready: int = 0
    waits_slid_out: int = 0
    timeouts: int = 0
    rejected_full: int = 0
    disconnected: int = 0
    uploads_parts: int = 0
    uploads_segments: int = 0
