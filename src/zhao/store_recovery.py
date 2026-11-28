"""Open a repo's LadybugDB store; rebuild it when it is unreadable (#58).

The store is a rebuildable index cache: a storage-version mismatch (a store
last written by a different LadybugDB build) or a corrupted WAL must not refuse
activation. We quarantine the unreadable store and its WAL — never the per-repo
journal — create a fresh store, and describe the rebuild so callers can report
it. A ``<store>.ladybug-version`` marker records the writer's build next to the
store for diagnosis.
"""

import time
from pathlib import Path

import ladybug

from zhao.graph import Graph, init_schema, open_graph


class StoreLockedError(RuntimeError):
    """The store lock stayed held past the bounded activate wait (bug 0c93f84).

    Raised by ``activate_repo`` only after the ~5s exponential retry budget is
    exhausted; the MCP layer maps it to a structured ``store_locked`` refusal.
    A non-lock open error propagates unchanged (never masked as a lock).
    """


# m3.md §3.5: bounded lock-wait/retry in the activate path (~5s, exponential).
_LOCK_WAIT_BUDGET = 5.0
_LOCK_WAIT_INITIAL = 0.05
_LOCK_WAIT_MAX_DELAY = 1.0


def _is_lock_error(exc: BaseException) -> bool:
    """Ladybug raises RuntimeError '... Could not set lock ...' when held."""
    return isinstance(exc, RuntimeError) and "could not set lock" in str(exc).lower()


def _open_graph_wait(store: Path) -> Graph:
    """Open the store, retrying with exponential backoff while its lock is held.

    Clean (unlocked) opens return on the first attempt. On budget exhaustion
    raises StoreLockedError; any non-lock RuntimeError is re-raised immediately.
    """
    deadline = time.monotonic() + _LOCK_WAIT_BUDGET
    delay = _LOCK_WAIT_INITIAL
    while True:
        try:
            return open_graph(store)
        except RuntimeError as exc:
            if not _is_lock_error(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StoreLockedError(str(exc)) from exc
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _LOCK_WAIT_MAX_DELAY)


def open_store(store: Path) -> tuple[Graph, dict | None]:
    """Open/init ``store``; quarantine + rebuild it when unreadable (#58).

    Returns ``(graph, rebuilt)`` where ``rebuilt`` is None for a clean open or
    ``{reason, detail, quarantined, previous_version}`` after a rebuild.
    """
    store = Path(store)
    rebuilt = None
    try:
        g = _open_and_init(store)
    except RuntimeError as exc:
        reason = _incompatible_reason(exc)
        if reason is None:
            raise
        rebuilt = _quarantine_unreadable(store, reason, exc)
        g = _open_and_init(store)
    _record_writer_version(store)
    return g, rebuilt


def _writer_version_marker(store: Path) -> Path:
    return store.with_name(store.name + ".ladybug-version")


def _read_writer_version(store: Path) -> str | None:
    try:
        text = _writer_version_marker(store).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return text or None


def _record_writer_version(store: Path) -> None:
    """Best-effort diagnostic marker: the LadybugDB build that last wrote it."""
    try:
        _writer_version_marker(store).write_text(
            getattr(ladybug, "__version__", "unknown") + "\n", encoding="utf-8"
        )
    except OSError:
        pass  # the marker is diagnostics only; never block activation


def _incompatible_reason(exc: BaseException) -> str | None:
    """Classify a store-open failure as rebuildable (or return None)."""
    msg = str(exc).lower()
    if "different version" in msg or "storage version" in msg:
        return "storage_version_mismatch"
    if "wal" in msg and "corrupt" in msg:
        return "corrupted_wal"
    return None


def _close_graph(g: Graph) -> None:
    try:
        g.conn.close()
    finally:
        g.db.close()


def _open_and_init(store: Path) -> Graph:
    g = _open_graph_wait(store)
    try:
        init_schema(g)
    except BaseException:
        _close_graph(g)
        raise
    return g


def _quarantine_unreadable(store: Path, reason: str, exc: BaseException) -> dict:
    """Move the store + its WAL aside (never the journal) and describe it."""
    previous = _read_writer_version(store)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    quarantined: list[str] = []
    for src in (store, store.with_name(store.name + ".wal")):
        if not src.exists():
            continue
        dst = src.with_name(src.name + ".bad-" + stamp)
        n = 1
        while dst.exists():  # never clobber an earlier quarantine
            dst = src.with_name(f"{src.name}.bad-{stamp}.{n}")
            n += 1
        src.rename(dst)
        quarantined.append(str(dst))
    return {
        "reason": reason,
        "detail": str(exc),
        "quarantined": quarantined,
        "previous_version": previous,
    }