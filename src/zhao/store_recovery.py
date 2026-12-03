"""Open a repo's LadybugDB store; rebuild it when it is unreadable (#58).

The store is a rebuildable index cache: a storage-version mismatch (a store
last written by a different LadybugDB build) or a corrupted WAL must not refuse
activation. We quarantine the unreadable store and its WAL — never the per-repo
journal — create a fresh store, and describe the rebuild so callers can report
it. A ``<store>.ladybug-version`` marker records the writer's build next to the
store for diagnosis.
"""

import errno
import fcntl
import time
from contextlib import contextmanager
from pathlib import Path

import ladybug

from zhao.graph import Graph, init_schema, open_graph


class StoreLockedError(RuntimeError):
    """The store lock stayed held past the bounded activate wait (bug 0c93f84).

    Raised by ``activate_repo`` only after the ~5s exponential retry budget is
    exhausted; the MCP layer maps it to a structured ``store_locked`` refusal
    that carries ``path`` and ``budget_s`` in its detail (#84), never only a
    static sentence. A non-lock open error propagates unchanged (never masked
    as a lock).
    """

    def __init__(self, path, budget_s: float, detail: str | None = None) -> None:
        self.path = str(path)
        self.budget_s = budget_s
        self.detail = detail
        message = f"store lock {self.path} stayed held past {budget_s:g}s"
        super().__init__(f"{message} ({detail})" if detail else message)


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
                raise StoreLockedError(
                    store, _LOCK_WAIT_BUDGET, detail=str(exc)
                ) from exc
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _LOCK_WAIT_MAX_DELAY)


def _dirty_marker(store: Path) -> Path:
    """Present while a process holds the store open; removed by a clean close."""
    return store.with_name(store.name + ".dirty")


def _heal_after_unclean_close(store: Path, g: Graph) -> None:
    """Rebuild the FTS index when the previous holder never closed the store.

    Ladybug replays its WAL after a crash, SIGTERM or ``kill -9`` but the
    replayed FTS index can be inconsistent: the next symbol delete then fails
    with "FTS index 'symbol_fts' is inconsistent ... Drop and recreate" and
    EVERY later call on the repo fails (found dogfooding the shared server,
    Dec 2026). Rebuilding the name_path index is cheap (~0.25 s per 2k symbols).
    """
    marker = _dirty_marker(store)
    if marker.exists():
        try:
            g.conn.execute("CALL DROP_FTS_INDEX('Symbol', 'symbol_fts')")
        except RuntimeError:
            pass  # never created: nothing to drop
        g.conn.execute("CALL CREATE_FTS_INDEX('Symbol', 'symbol_fts', ['name_path'])")
    marker.touch()


def mark_clean(store: Path | str) -> None:
    """A clean close: the next open can trust the FTS index."""
    _dirty_marker(Path(store)).unlink(missing_ok=True)


def open_store(store: Path) -> tuple[Graph, dict | None]:
    """Open/init ``store``; quarantine + rebuild it when unreadable (#58).

    Returns ``(graph, rebuilt)`` where ``rebuilt`` is None for a clean open or
    ``{reason, detail, quarantined, previous_version}`` after a rebuild.

    EVERY open takes an exclusive per-store lock beside the database BEFORE
    touching it, so an ordinary opener cannot slip into a recovery window (after
    the old DB is renamed, before the fresh one exists) and recreate the path.
    The lock is held through open/schema-init and through quarantine/reopen, and
    released before the returned graph is used — never for its lifetime. Wait is
    bounded; expiry is ``StoreLockedError``.
    """
    store = Path(store)
    rebuilt = None
    with _recovery_lock(store):
        try:
            g = _open_and_init(store)
        except RuntimeError as exc:
            # Under the lock no other opener/recoverer can be mid-rename, so
            # this failure is authoritative: quarantine only a rebuildable one.
            reason = _incompatible_reason(exc)
            if reason is None:
                raise
            rebuilt = _quarantine_unreadable(store, reason, exc)
            g = _open_and_init(store)
        _heal_after_unclean_close(store, g)
    _record_writer_version(store)
    return g, rebuilt


def _recovery_lock_path(store: Path) -> Path:
    """Cross-process open/recovery lock for THIS store path (#58 race)."""
    return store.with_name(store.name + ".recovery.lock")


@contextmanager
def _recovery_lock(store: Path):
    """Exclusive flock serializing opens and recovery of one store.

    Every production open (``open_store``) takes it before opening the DB;
    quarantine and reopen happen under the same hold, so no process can observe
    or recreate the store mid-recovery. The lock is NOT held for the lifetime
    of the opened graph — Ladybug's own store lock covers that. Acquisition is
    bounded; on timeout raises ``StoreLockedError`` (MCP ``store_locked``).
    """
    path = _recovery_lock_path(store)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    deadline = time.monotonic() + _LOCK_WAIT_BUDGET
    delay = _LOCK_WAIT_INITIAL
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StoreLockedError(path, _LOCK_WAIT_BUDGET) from exc
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, _LOCK_WAIT_MAX_DELAY)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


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
    """Move the store + its WAL aside (never the journal) and describe it.

    The WAL is renamed BEFORE the main DB on purpose: if recovery dies between
    the two renames, the old incompatible DB is still at the store path and the
    next open detects and rebuilds it. The opposite order would leave no DB but
    an orphaned old WAL, and a fresh empty DB could be created beside it.
    """
    previous = _read_writer_version(store)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    quarantined: list[str] = []
    for src in (store.with_name(store.name + ".wal"), store):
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