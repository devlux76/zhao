"""Process-wide concurrency limiters for MCP tool work (spec #199 section 5.6).

Stdlib only. Sizes are read from the environment lazily, at first use, so tests can
set them before the first call and ``reset()`` to pick up new values.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable

from zhao import store


def _env_int(name: str, default: int) -> int:
    """Positive integer from ``name``; unset, invalid or <= 0 gives ``default``."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


class LimitBusy(RuntimeError):
    """The wait queue is full, or no slot came free in time: a retryable ``busy``."""

    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"{name} limit busy: {reason}")
        self.name = name
        self.reason = reason


def _wait_s() -> float:
    """Longest wait for a slot: ``ZHAO_LIMIT_WAIT_S`` if positive, else 120 s."""
    try:
        value = float(os.environ.get("ZHAO_LIMIT_WAIT_S", ""))
    except ValueError:
        return 120.0
    return value if value > 0 else 120.0


class Limit:
    """At most ``size`` holders and ``max_waiting`` waiters at once; never waits forever.

    A caller beyond the queue bound, or one that waits longer than ``ZHAO_LIMIT_WAIT_S``,
    gets :class:`LimitBusy` (the tool refuses ``busy``). ``in_use`` and ``waiting`` are
    reported by :func:`status`.
    """

    def __init__(self, name: str, size: int, max_waiting: int | None = None) -> None:
        self.name = name
        self.size = size
        self.max_waiting = max_waiting
        self._sem = threading.BoundedSemaphore(size)
        self._lock = threading.Lock()
        self._in_use = 0
        self._waiting = 0

    def __enter__(self) -> Limit:
        if self._sem.acquire(blocking=False):
            with self._lock:
                self._in_use += 1
            return self
        with self._lock:
            if self.max_waiting is not None and self._waiting >= self.max_waiting:
                raise LimitBusy(self.name, f"{self._waiting} callers already queued")
            self._waiting += 1
        wait = _wait_s()
        try:
            got = self._sem.acquire(timeout=wait)
        finally:
            with self._lock:
                self._waiting -= 1
        if not got:
            raise LimitBusy(self.name, f"no slot free within {wait:g}s")
        with self._lock:
            self._in_use += 1
        return self

    def __exit__(self, *exc: object) -> None:
        with self._lock:
            self._in_use -= 1
        self._sem.release()

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"limit": self.size, "in_use": self._in_use, "waiting": self._waiting}


_module_lock = threading.Lock()
_singletons: dict[str, Limit] = {}


def _get(key: str, size: Callable[[], int], max_waiting: Callable[[], int | None] = lambda: None) -> Limit:
    with _module_lock:
        limit = _singletons.get(key)
        if limit is None:
            limit = _singletons[key] = Limit(key, size(), max_waiting())
        return limit


def reads() -> Limit:
    """Read-tool limiter; default size is the reader pool size (``store.read_pool_size``)."""
    return _get("reads", lambda: _env_int("ZHAO_READ_CONCURRENCY", store.read_pool_size()))


def writes() -> Limit:
    """Write-tool limiter, default ``min(16, 2*cpu)``; at most ``ZHAO_MAX_QUEUED_COMMITS``
    (default 256) callers wait for a slot, beyond that the tool refuses ``busy``."""
    return _get(
        "writes",
        lambda: _env_int("ZHAO_WRITE_CONCURRENCY", min(16, 2 * (os.cpu_count() or 1))),
        lambda: _env_int("ZHAO_MAX_QUEUED_COMMITS", 256),
    )


def checks() -> Limit:
    """Container-check limiter, default 2."""
    return _get("checks", lambda: _env_int("ZHAO_CHECK_CONCURRENCY", 2))


def reset() -> None:
    """Drop the singletons so the next use re-reads the environment (tests)."""
    with _module_lock:
        _singletons.clear()


def status() -> dict[str, dict[str, int]]:
    return {"reads": reads().snapshot(), "writes": writes().snapshot(), "checks": checks().snapshot()}
