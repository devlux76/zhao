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


class Limit:
    """A counting limit: at most ``size`` holders at once; ``in_use`` is observable."""

    def __init__(self, name: str, size: int) -> None:
        self.name = name
        self.size = size
        self._sem = threading.BoundedSemaphore(size)
        self._lock = threading.Lock()
        self._in_use = 0

    def __enter__(self) -> Limit:
        self._sem.acquire()
        with self._lock:
            self._in_use += 1
        return self

    def __exit__(self, *exc: object) -> None:
        with self._lock:
            self._in_use -= 1
        self._sem.release()

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"limit": self.size, "in_use": self._in_use}


_module_lock = threading.Lock()
_singletons: dict[str, Limit] = {}


def _get(key: str, size: Callable[[], int]) -> Limit:
    with _module_lock:
        limit = _singletons.get(key)
        if limit is None:
            limit = _singletons[key] = Limit(key, size())
        return limit


def reads() -> Limit:
    """Read-tool limiter; default size is the reader pool size (``store.read_pool_size``)."""
    return _get("reads", lambda: _env_int("ZHAO_READ_CONCURRENCY", store.read_pool_size()))


def writes() -> Limit:
    """Write-tool limiter, default ``min(16, 2*cpu)``."""
    return _get("writes", lambda: _env_int("ZHAO_WRITE_CONCURRENCY", min(16, 2 * (os.cpu_count() or 1))))


def checks() -> Limit:
    """Container-check limiter, default 2."""
    return _get("checks", lambda: _env_int("ZHAO_CHECK_CONCURRENCY", 2))


def reset() -> None:
    """Drop the singletons so the next use re-reads the environment (tests)."""
    with _module_lock:
        _singletons.clear()


def status() -> dict[str, dict[str, int]]:
    return {"reads": reads().snapshot(), "writes": writes().snapshot(), "checks": checks().snapshot()}
