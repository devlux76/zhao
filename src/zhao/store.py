"""Ladybug v2 graph store, recovery locks, per-pack stamps, and parse caches.

Strict downward dependencies: Python stdlib, ``ladybug``, ``zhao.plugins``,
and ``zhao.sdk`` only (never ``zhao.resolver`` or ``zhao.indexer``).
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import secrets
import threading
import time
import types
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

import ladybug

from zhao import fsio, paths
from zhao.plugins import PackRegistry, registry as default_registry
from zhao.sdk import (
    CALL_REF_KIND,
    EXTERNAL_REF_KIND,
    Analysis,
    BaseLanguagePack,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
)

STORE_SCHEMA_VERSION = "2"
SCHEMA_VERSION_KEY = "store_schema_version"
EXTRACT_STAMP_PREFIX = "pack_extract:"
RESOLVE_STAMP_PREFIX = "pack_resolve:"
RESOLVABLE_REF_KINDS = frozenset({CALL_REF_KIND, EXTERNAL_REF_KIND})

_ID_MASK = 0x7FFF_FFFF_FFFF_FFFF
_LOCK_WAIT_BUDGET = 5.0
_LOCK_WAIT_INITIAL = 0.05
_LOCK_WAIT_MAX_DELAY = 1.0

_SCHEMA = (
    "CREATE NODE TABLE IF NOT EXISTS File(path STRING, lang STRING, sha256 STRING, "
    "mtime_ns INT64, size INT64, indexed_at INT64, imports_json STRING, PRIMARY KEY(path))",
    "CREATE NODE TABLE IF NOT EXISTS Symbol("
    "id INT64, file STRING, name_path STRING, kind STRING, "
    "start_byte INT64, end_byte INT64, body_start INT64, body_end INT64, "
    "sig_hash STRING, body_status STRING, signature STRING, PRIMARY KEY(id))",
    "CREATE NODE TABLE IF NOT EXISTS Ref("
    "id INT64, file STRING, target_name STRING, kind STRING, "
    "start_byte INT64, end_byte INT64, resolved BOOL, PRIMARY KEY(id))",
    "CREATE NODE TABLE IF NOT EXISTS Meta(k STRING, v STRING, PRIMARY KEY(k))",
    "CREATE REL TABLE IF NOT EXISTS DEFINES(FROM File TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS USES(FROM Ref TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS IN_SYMBOL(FROM Ref TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS IMPORTS(FROM File TO File)",
)


class StoreLockedError(RuntimeError):
    """The store or recovery lock stayed held past the bounded wait budget."""

    def __init__(self, path: str | Path, budget_s: float, detail: str | None = None) -> None:
        self.path = str(path)
        self.budget_s = budget_s
        self.detail = detail
        msg = f"store lock {self.path} stayed held past {budget_s:g}s"
        super().__init__(f"{msg} ({detail})" if detail else msg)


class _SchemaMismatchError(RuntimeError):
    def __init__(self, previous: str | None) -> None:
        self.previous = previous
        super().__init__(
            f"store schema version {previous!r} != {STORE_SCHEMA_VERSION!r}"
        )


@dataclass(eq=False)
class Snapshot:
    """Per-generation view of the warm caches, paired with a reader's Ladybug tx."""

    gen: int
    files: dict[str, tuple[str, int, int]] | None
    meta: dict[str, tuple[str, str]] | None
    defs: dict[str, list[tuple[int, str]]] | None
    names: dict[str, list[int]] | None
    memo: dict[Any, Any] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


class VersionStore:
    """Thread-safe retained pre-overwrite file bytes, keyed by sha256 hex.

    Each version records ``retired_at_gen``: the generation whose commit retired
    it. Only readers whose snapshot gen is below that need the bytes.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[int, bytes]] = {}
        self._nbytes = 0

    def retain(self, data: bytes, retired_at_gen: int) -> str:
        sha = hashlib.sha256(data).hexdigest()
        with self._lock:
            old = self._items.get(sha)
            if old is None:
                self._items[sha] = (retired_at_gen, data)
                self._nbytes += len(data)
            elif retired_at_gen > old[0]:
                self._items[sha] = (retired_at_gen, old[1])
            self._evict_locked()
        return sha

    def get(self, sha: str) -> bytes | None:
        with self._lock:
            item = self._items.get(sha)
        return None if item is None else item[1]

    def get_item(self, sha: str) -> tuple[int, bytes] | None:
        """``(retired_at_gen, bytes)`` for ``sha``, or None."""
        with self._lock:
            return self._items.get(sha)

    def prune(self, min_active_gen: int | None) -> int:
        """Drop versions with ``retired_at_gen <= min_active_gen`` (all if None)."""
        with self._lock:
            if min_active_gen is None:
                doomed = list(self._items)
            else:
                doomed = [k for k, (g, _) in self._items.items() if g <= min_active_gen]
            for k in doomed:
                self._nbytes -= len(self._items.pop(k)[1])
            return len(doomed)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def _evict_locked(self) -> None:
        cap = _version_cap_bytes()
        if self._nbytes <= cap:
            return
        for k, (_, data) in sorted(self._items.items(), key=lambda kv: kv[1][0]):
            if self._nbytes <= cap:
                break
            del self._items[k]
            self._nbytes -= len(data)


def _version_cap_bytes() -> int:
    """``ZHAO_VERSION_BYTES`` if a positive integer, else 256 MiB (never raises mid-commit)."""
    default = 256 * 1024 * 1024
    try:
        value = int(os.environ.get("ZHAO_VERSION_BYTES", ""))
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass
class GraphStore:
    """Embedded Ladybug database handle, per-repo RLock, and warm caches."""

    db: ladybug.Database
    conn: ladybug.Connection
    path: Path
    root: Path | None = None
    writer_lock: threading.RLock = field(default_factory=threading.RLock)
    rebuilt: dict[str, Any] | None = None
    needs_resolve_langs: set[str] = field(default_factory=set)
    _np_cache: dict[str, list[int]] | None = None
    _file_cache: dict[str, tuple[str, int, int]] | None = None
    _ref_cache: dict[str, tuple[list[list[Any]], dict[int, str]]] | None = None
    _vcache: dict[int, Any] | None = None
    _files_gen: int = 0
    _map_memo: dict[tuple[str, str], dict[str, str | None]] | None = None
    _map_memo_gen: int = -1
    _module_paths: dict[str, dict[str, set[str]]] | None = None
    _meta_cache: dict[str, tuple[str, str]] | None = None
    _defs_cache: dict[str, list[tuple[int, str]]] | None = None
    readers: "ReaderPool | None" = None
    _tls: threading.local = field(default_factory=threading.local)
    snapshot: "Snapshot | None" = None
    publish_lock: threading.Lock = field(default_factory=threading.Lock)
    _gen: int = 0
    versions: VersionStore = field(default_factory=VersionStore)
    _active_gens: Counter = field(default_factory=Counter)
    # Fresh per open: generations restart at each open, so a tx's base_gen is only meaningful
    # while the epoch matches.
    epoch: str = field(default_factory=lambda: secrets.token_hex(8))
    # Per-repo transaction store (zhao.txstore), opened lazily by zhao.txn; duck-typed here.
    _txstore: Any = None


def read_pool_size() -> int:
    """Read-tool concurrency: ``ZHAO_READ_CONCURRENCY`` if positive, else a CPU-based default."""
    try:
        override = int(os.environ.get("ZHAO_READ_CONCURRENCY", ""))
    except ValueError:
        override = 0
    if override > 0:
        return override
    return min(32, 4 * (os.cpu_count() or 1))


def write_pool_size() -> int:
    """Write-tool concurrency, mirrored from ``limits.writes`` for pool headroom."""
    try:
        override = int(os.environ.get("ZHAO_WRITE_CONCURRENCY", ""))
    except ValueError:
        override = 0
    return override if override > 0 else min(16, 2 * (os.cpu_count() or 1))


def reader_pool_size() -> int:
    """Reader connections: read concurrency plus headroom for writer-side planning.

    Write tools also check a reader out of this pool while planning, so sizing the
    pool to the read limit alone lets in-flight reads starve every write.
    """
    return read_pool_size() + write_pool_size()


class PoolBusyError(RuntimeError):
    """No reader connection came free within ``ZHAO_READ_WAIT_S``: a retryable ``busy``."""


def read_wait_s() -> float:
    """Longest wait for a pooled reader: ``ZHAO_READ_WAIT_S`` if positive, else 30 s."""
    try:
        value = float(os.environ.get("ZHAO_READ_WAIT_S", ""))
    except ValueError:
        return 30.0
    return value if value > 0 else 30.0


class ReaderPool:
    """Bounded LIFO pool of extra Ladybug connections to one Database."""

    def __init__(self, db: ladybug.Database, size: int) -> None:
        self._db = db
        self._size = max(1, size)
        self._cond = threading.Condition()
        self._idle: list[ladybug.Connection] = []
        self._all: list[ladybug.Connection] = []
        self._closed = False
        self._out = 0  # checked-out connections (drained by close)
        self._on_drained: Callable[[], None] | None = None

    def get(self, timeout: float | None = None) -> ladybug.Connection:
        """A reader connection; :class:`PoolBusyError` if none frees up within ``timeout``."""
        wait = read_wait_s() if timeout is None else timeout
        deadline = time.monotonic() + wait
        with self._cond:
            while True:
                if self._closed:
                    raise RuntimeError("ReaderPool is closed")
                if self._idle:
                    self._out += 1
                    return self._idle.pop()
                if len(self._all) < self._size:
                    conn = ladybug.Connection(self._db)
                    self._all.append(conn)
                    self._out += 1
                    return conn
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PoolBusyError(f"no reader connection free within {wait:g}s")
                self._cond.wait(remaining)

    def put(self, conn: ladybug.Connection) -> None:
        last: Callable[[], None] | None = None
        with self._cond:
            self._out -= 1
            if not self._closed:
                self._idle.append(conn)
                self._cond.notify_all()
                return
            # Pool closed (or closing): a late returner closes its own connection.
            if conn in self._all:
                self._all.remove(conn)
            if self._out == 0 and self._on_drained is not None:
                last, self._on_drained = self._on_drained, None
            self._cond.notify_all()
        conn.close()
        if last is not None:
            last()  # the store close deferred by a timed-out drain

    def close(self, drain_s: float = 30.0, on_drained: Callable[[], None] | None = None) -> bool:
        """Close the pool; True if every reader came back within ``drain_s``.

        If the drain times out, ``on_drained`` runs when the last checked-out reader is put
        back, so the caller can defer closing the database underneath it.
        """
        deadline = time.monotonic() + drain_s
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            # Drain: wait for every checked-out connection to be put back, within budget.
            while self._out > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            idle = list(self._idle)
            self._idle.clear()
            for conn in idle:
                self._all.remove(conn)
            drained = self._out == 0
            if not drained:
                self._on_drained = on_drained
        # Connections still checked out after a timed-out drain stay in _all; their put() closes them.
        for conn in idle:
            conn.close()
        return drained


# --- Core-owned bounded LRU parse/extract/analyze caches -------------------

_CACHE_LOCK = threading.RLock()
_SOURCE_MAX = 128
_ITEM_MAX = 256
_SOURCE_CACHE: OrderedDict[str, bytes] = OrderedDict()
_TREE_CACHE: OrderedDict[tuple[str, ...], Any] = OrderedDict()
_EXTRACT_CACHE: OrderedDict[tuple[str, ...], Extraction] = OrderedDict()
_ANALYSIS_CACHE: OrderedDict[tuple[str, ...], Analysis] = OrderedDict()


def grammar_suffix(path: str) -> str:
    return Path(path).suffix.lower()


def remember_source(source: bytes) -> str:
    digest = hashlib.sha256(source).hexdigest()
    with _CACHE_LOCK:
        _SOURCE_CACHE[digest] = source
        _SOURCE_CACHE.move_to_end(digest)
        while len(_SOURCE_CACHE) > _SOURCE_MAX:
            _SOURCE_CACHE.popitem(last=False)
    return digest


def cached_source(digest: str) -> bytes | None:
    with _CACHE_LOCK:
        data = _SOURCE_CACHE.get(digest)
        if data is not None:
            _SOURCE_CACHE.move_to_end(digest)
        return data


def _lru_get(cache: OrderedDict, key: tuple[str, ...]) -> Any:
    with _CACHE_LOCK:
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
        return hit


def _lru_put(cache: OrderedDict, key: tuple[str, ...], val: Any) -> Any:
    with _CACHE_LOCK:
        cache[key] = val
        cache.move_to_end(key)
        while len(cache) > _ITEM_MAX:
            cache.popitem(last=False)
    return val


def parse_cached(pack: BaseLanguagePack, path: str, source: bytes) -> Any:
    digest = remember_source(source)
    key = (pack.language_id, pack.extract_version, path, digest)
    hit = _lru_get(_TREE_CACHE, key)
    if hit is None:
        hit = _lru_put(_TREE_CACHE, key, pack.parse(path, source))
    # Never hand out the cached Tree itself: each caller gets its own copy, so threads don't share one.
    # Packs may return non-tree-sitter parse results (test doubles); those have no copy() and are returned as-is.
    copier = getattr(hit, "copy", None)
    return copier() if callable(copier) else hit


def extract_cached(pack: BaseLanguagePack, path: str, source: bytes) -> Extraction:
    digest = remember_source(source)
    key = (pack.language_id, pack.extract_version, grammar_suffix(path), digest)
    hit = _lru_get(_EXTRACT_CACHE, key)
    if hit is not None:
        return hit
    tree = parse_cached(pack, path, source)
    return _lru_put(_EXTRACT_CACHE, key, pack.extract(tree, source))


def analyze_cached(pack: BaseLanguagePack, path: str, source: bytes) -> Analysis:
    digest = remember_source(source)
    key = (
        pack.language_id,
        pack.extract_version,
        pack.resolution_version,
        grammar_suffix(path),
        digest,
    )
    hit = _lru_get(_ANALYSIS_CACHE, key)
    if hit is not None:
        return hit
    tree = parse_cached(pack, path, source)
    return _lru_put(_ANALYSIS_CACHE, key, pack.analyze(tree))


def source_for_file(store: GraphStore, file: str, digest: str) -> bytes | None:
    source = cached_source(digest)
    if source is not None:
        return source
    if store.root is not None:
        try:
            data = fsio.contained_read(store.root, file)
        except paths.OutsideRepoError:
            raise
        except OSError:
            return None
        if hashlib.sha256(data).hexdigest() == digest:
            return data
    return None


# --- Store lifecycle, locks & recovery -------------------------------------


def rows(store: GraphStore, query: str, params: dict[str, Any] | None = None) -> list[list[Any]]:
    """Run a query: a short read_view unless this thread is bound or holds the writer lock.

    A thread inside the committer section already owns ``store.conn`` (nobody else uses it
    without the writer lock), so it reads the latest committed state there instead of
    waiting for a pooled reader while every other writer queues behind it.
    """
    # ``_is_owned`` is a CPython RLock detail: an injected lock may not expose it.
    # Without the probe we cannot know this thread holds the section, so take the
    # pooled reader (safe, just potentially slower) instead of raising for every call.
    owns = getattr(store.writer_lock, "_is_owned", None)
    if (
        getattr(store._tls, "mode", None) is None
        and store.readers is not None
        and not (owns() if callable(owns) else False)
    ):
        with read_view(store):
            return _collect_rows(current_conn(store), query, params)
    return _collect_rows(current_conn(store), query, params)


def _collect_rows(
    conn: ladybug.Connection, query: str, params: dict[str, Any] | None
) -> list[list[Any]]:
    result = conn.execute(query, params or {})
    out: list[list[Any]] = []
    while result.has_next():
        out.append(result.get_next())
    return out


def current_conn(store: GraphStore) -> ladybug.Connection:
    """The connection bound to this thread by read_view/write_tx, else ``store.conn``."""
    bound = getattr(store._tls, "conn", None)
    return bound if bound is not None else store.conn


@contextmanager
def write_tx(store: GraphStore) -> Iterator[None]:
    """Explicit write transaction on ``store.conn``; nested blocks are counted, not sent."""
    tls = store._tls
    mode = getattr(tls, "mode", None)
    if mode == "write":
        tls.depth += 1
        try:
            yield
        finally:
            tls.depth -= 1
        return
    if mode == "read":
        raise RuntimeError("write_tx inside read_view")
    store.writer_lock.acquire()
    try:
        conn = store.conn
        conn.execute("BEGIN TRANSACTION")
        tls.conn, tls.mode, tls.depth, tls.snap = conn, "write", 1, None
        try:
            yield
            snap = _capture(store, store._gen + 1)
            with store.publish_lock:
                conn.execute("COMMIT")
                store._gen = snap.gen
                store.snapshot = snap
                store.versions.prune(_prune_bound(store))
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except RuntimeError as exc:
                if "No active transaction" not in str(exc):
                    raise
            reset_warm_maps(store)
            raise
        finally:
            tls.conn, tls.mode, tls.depth, tls.snap = None, None, 0, None
    finally:
        store.writer_lock.release()


@contextmanager
def read_view(store: GraphStore) -> Iterator[None]:
    """Consistent read-only snapshot on a pooled connection; reused if already bound."""
    tls = store._tls
    if getattr(tls, "mode", None) is not None or store.readers is None:
        yield
        return
    conn = store.readers.get()
    try:
        with store.publish_lock:
            snap = store.snapshot
            conn.execute("BEGIN TRANSACTION READ ONLY")
            if snap is not None:
                store._active_gens[snap.gen] += 1
        tls.conn, tls.mode, tls.depth, tls.snap = conn, "read", 0, snap
        try:
            yield
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except RuntimeError as exc:
                if "No active transaction" not in str(exc):
                    raise
            raise
        finally:
            tls.conn, tls.mode, tls.depth, tls.snap = None, None, 0, None
            if snap is not None:
                _release_reader_gen(store, snap.gen)
    finally:
        store.readers.put(conn)


def _min_active_gen(store: GraphStore) -> int | None:
    """Smallest snapshot gen held by a live reader, or None. Caller holds publish_lock."""
    return min(store._active_gens) if store._active_gens else None


def _prune_bound(store: GraphStore) -> int:
    """Highest retired_at_gen that no live or future reader can need. Caller holds publish_lock.

    With live readers: the oldest one's gen. With none: the PUBLISHED gen, never beyond it, so a
    version retained for a commit that has not published yet survives until that commit publishes
    (a reader arriving meanwhile still gets the old snapshot and needs the old bytes).
    """
    active = _min_active_gen(store)
    return store._gen if active is None else min(active, store._gen)


def _release_reader_gen(store: GraphStore, gen: int) -> None:
    with store.publish_lock:
        left = store._active_gens[gen] - 1
        if left > 0:
            store._active_gens[gen] = left
        else:
            store._active_gens.pop(gen, None)
        store.versions.prune(_prune_bound(store))


def close_store(store: GraphStore) -> None:
    """Close the store; a reader still running after the drain keeps the database open
    until it returns its connection (the database is never closed underneath a query)."""

    def close_db() -> None:
        try:
            store.conn.close()
        finally:
            store.db.close()

    with store.writer_lock:
        if store._txstore is not None:
            store._txstore.conn.close()
            store._txstore = None
        if store.readers is not None and not store.readers.close(on_drained=close_db):
            return
        close_db()


def _is_lock_error(exc: BaseException) -> bool:
    return isinstance(exc, RuntimeError) and "could not set lock" in str(exc).lower()


@contextmanager
def _recovery_lock(store_path: Path, budget_s: float):
    lock_path = store_path.with_name(store_path.name + ".recovery.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    deadline = time.monotonic() + budget_s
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
                    raise StoreLockedError(
                        lock_path, budget_s, detail=str(exc)
                    ) from exc
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, _LOCK_WAIT_MAX_DELAY)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _open_db_wait(store_path: Path, budget_s: float) -> GraphStore:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + budget_s
    delay = _LOCK_WAIT_INITIAL
    while True:
        try:
            db = ladybug.Database(store_path)
            return GraphStore(db=db, conn=ladybug.Connection(db), path=store_path)
        except RuntimeError as exc:
            if not _is_lock_error(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StoreLockedError(store_path, budget_s, detail=str(exc)) from exc
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, _LOCK_WAIT_MAX_DELAY)


def _init_schema(store: GraphStore) -> None:
    for stmt in _SCHEMA:
        store.conn.execute(stmt)
    ver_rows = rows(
        store, "MATCH (m:Meta {k: $k}) RETURN m.v", {"k": SCHEMA_VERSION_KEY}
    )
    if ver_rows:
        if ver_rows[0][0] != STORE_SCHEMA_VERSION:
            raise _SchemaMismatchError(str(ver_rows[0][0]))
    else:
        has_existing = (
            rows(store, "MATCH (f:File) RETURN count(f)")[0][0] > 0
            or rows(store, "MATCH (m:Meta) RETURN count(m)")[0][0] > 0
        )
        if has_existing:
            raise _SchemaMismatchError("1")
        store.conn.execute(
            "CREATE (m:Meta {k: $k, v: $v})",
            {"k": SCHEMA_VERSION_KEY, "v": STORE_SCHEMA_VERSION},
        )
    try:
        store.conn.execute("LOAD EXTENSION FTS")
    except Exception:
        try:
            store.conn.execute("INSTALL FTS")
            store.conn.execute("LOAD EXTENSION FTS")
        except Exception as exc:
            raise RuntimeError(
                f"Ladybug FTS extension unavailable (offline or load failure): {exc}"
            ) from exc
    try:
        store.conn.execute(
            "CALL CREATE_FTS_INDEX('Symbol', 'symbol_fts', ['name_path'])"
        )
    except Exception as exc:
        if "already exists" not in str(exc).lower():
            raise


def _quarantine(store_path: Path, reason: str, exc: BaseException, previous: str | None) -> dict[str, Any]:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    quarantined: list[str] = []
    # Never touch sibling *.journal* files — only the Ladybug WAL and DB path.
    for src in (store_path.with_name(store_path.name + ".wal"), store_path):
        if not src.exists():
            continue
        dst = src.with_name(f"{src.name}.bad-{stamp}")
        idx = 1
        while dst.exists():
            dst = src.with_name(f"{src.name}.bad-{stamp}.{idx}")
            idx += 1
        src.rename(dst)
        quarantined.append(str(dst))
    return {
        "reason": reason,
        "detail": str(exc),
        "quarantined": quarantined,
        "previous_version": previous,
    }


def _rebuild_reason(exc: BaseException, existed_before: bool) -> tuple[str | None, str | None]:
    if isinstance(exc, _SchemaMismatchError):
        return "schema_version_mismatch", exc.previous
    if isinstance(exc, StoreLockedError):
        return None, None
    msg = str(exc).lower()
    if "different version" in msg or "storage version" in msg:
        return "storage_version_mismatch", None
    if "wal" in msg and "corrupt" in msg:
        return "corrupted_wal", None
    if existed_before and isinstance(exc, RuntimeError) and "fts extension unavailable" not in msg:
        return "corrupted_store", None
    return None, None


def open_store(
    store_path: str | Path,
    *,
    pack_registry: PackRegistry | None = None,
    lock_budget_s: float = _LOCK_WAIT_BUDGET,
) -> tuple[GraphStore, dict[str, Any] | None]:
    """Open/initialize a v2 Ladybug store, quarantining incompatible/corrupt stores."""
    path = Path(store_path)
    rebuilt: dict[str, Any] | None = None
    with _recovery_lock(path, lock_budget_s):
        existed = path.exists() or path.with_name(path.name + ".wal").exists()
        try:
            store = _open_db_wait(path, lock_budget_s)
            try:
                _init_schema(store)
            except BaseException:
                close_store(store)
                raise
        except Exception as exc:
            reason, prev = _rebuild_reason(exc, existed)
            if reason is None:
                raise
            rebuilt = _quarantine(path, reason, exc, prev)
            store = _open_db_wait(path, lock_budget_s)
            try:
                _init_schema(store)
            except BaseException:
                close_store(store)
                raise
    store.rebuilt = rebuilt
    sync_pack_stamps(store, pack_registry)
    store.readers = ReaderPool(store.db, reader_pool_size())
    publish_snapshot(store)
    return store, rebuilt


# --- Per-pack extract_version & resolution_version stamps ------------------


def _meta_get(store: GraphStore, key: str) -> str | None:
    res = rows(store, "MATCH (m:Meta {k: $k}) RETURN m.v", {"k": key})
    return str(res[0][0]) if res else None


def _meta_set(store: GraphStore, key: str, value: str) -> None:
    current_conn(store).execute("MERGE (m:Meta {k: $k}) SET m.v = $v", {"k": key, "v": value})


def sync_pack_stamps(
    store: GraphStore, pack_registry: PackRegistry | None = None
) -> None:
    """Check active packs' ``extract_version`` and ``resolution_version`` stamps."""
    reg = default_registry() if pack_registry is None else pack_registry
    with write_tx(store):
        for pack in reg.packs.values():
            lang = pack.language_id
            ekey = EXTRACT_STAMP_PREFIX + lang
            if _meta_get(store, ekey) != pack.extract_version:
                store.conn.execute(
                    "MATCH (f:File) WHERE f.lang = $lang SET f.sha256 = ''",
                    {"lang": lang},
                )
                reset_warm_maps(store)
                store.needs_resolve_langs.add(lang)
                _meta_set(store, ekey, pack.extract_version)
            rkey = RESOLVE_STAMP_PREFIX + lang
            if _meta_get(store, rkey) != pack.resolution_version:
                store.needs_resolve_langs.add(lang)


def mark_pack_resolved(store: GraphStore, lang: str, resolution_version: str) -> None:
    with write_tx(store):
        _meta_set(store, RESOLVE_STAMP_PREFIX + lang, resolution_version)
        store.needs_resolve_langs.discard(lang)


# --- Warm in-memory caches & graph write primitives ------------------------


def reset_warm_maps(store: GraphStore) -> None:
    store._np_cache = None
    store._file_cache = None
    store._ref_cache = None
    store._meta_cache = None
    store._defs_cache = None
    store._files_gen += 1


def invalidate_symbol_cache(store: GraphStore) -> None:
    store._np_cache = None
    store._files_gen += 1


def _capture(store: GraphStore, gen: int) -> Snapshot:
    """Shallow copies of the working caches (writers replace values, never mutate them)."""
    def _copy(d: dict | None) -> dict | None:
        return None if d is None else dict(d)

    return Snapshot(
        gen=gen,
        files=_copy(store._file_cache),
        meta=_copy(store._meta_cache),
        defs=_copy(store._defs_cache),
        names=_copy(store._np_cache),
    )


def publish_snapshot(store: GraphStore) -> Snapshot:
    """Publish the current working caches as the next generation's snapshot."""
    with store.publish_lock:
        store._gen += 1
        snap = _capture(store, store._gen)
        store.snapshot = snap
        store.versions.prune(_prune_bound(store))
        return snap


def retain_version(store: GraphStore, data: bytes) -> str:
    """Keep the pre-overwrite bytes of a file the commit about to publish retires."""
    return store.versions.retain(data, store._gen + 1)


def version_bytes(store: GraphStore, sha: str) -> bytes | None:
    """Retained bytes for ``sha`` if a live reader may still need them."""
    return store.versions.get(sha)


def snapshot_bytes(store: GraphStore, sha: str) -> bytes | None:
    """Retained bytes for ``sha`` only when this thread's snapshot predates the commit that
    retired them. Disk drift that no zhao commit explains (a formatter, ``git checkout``) is
    not covered: the reader must see ``stale_revision``, not old bytes."""
    snap = current_snapshot(store)
    if snap is None:
        return None
    item = store.versions.get_item(sha)
    if item is None or item[0] <= snap.gen:
        return None
    return item[1]


def current_snapshot(store: GraphStore) -> Snapshot | None:
    """The snapshot bound to this thread by read_view, else None."""
    tls = store._tls
    if getattr(tls, "mode", None) != "read":
        return None
    return getattr(tls, "snap", None)


def _build_file_map(store: GraphStore) -> dict[str, tuple[str, int, int]]:
    return {
        p: (sha, mt, sz)
        for p, sha, mt, sz in rows(
            store, "MATCH (f:File) RETURN f.path, f.sha256, f.mtime_ns, f.size"
        )
    }


def _build_file_meta(store: GraphStore) -> dict[str, tuple[str, str]]:
    return {
        p: (lang, sha)
        for p, lang, sha in rows(store, "MATCH (f:File) RETURN f.path, f.lang, f.sha256")
    }


def _build_defs(store: GraphStore) -> dict[str, list[tuple[int, str]]]:
    out: dict[str, list[tuple[int, str]]] = {}
    for f, sid, np in rows(
        store, "MATCH (f:File)-[:DEFINES]->(s:Symbol) RETURN f.path, s.id, s.name_path"
    ):
        out.setdefault(f, []).append((sid, np))
    return out


def _build_names(store: GraphStore) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for sid, np in rows(store, "MATCH (s:Symbol) RETURN s.id, s.name_path"):
        out.setdefault(np, []).append(sid)
    return out


def _snap_view(snap: Snapshot, field_name: str, build: Callable[[], dict]) -> types.MappingProxyType:
    """Read-only view of one snapshot field, computed once per generation under snap.lock."""
    value = getattr(snap, field_name)
    if value is None:
        with snap.lock:
            value = getattr(snap, field_name)
            if value is None:
                value = build()
                setattr(snap, field_name, value)
    return types.MappingProxyType(value)


def _unbound_reader(store: GraphStore) -> bool:
    """True for a thread outside read_view/write_tx once readers exist.

    Store-level caches belong to the writer (it invalidates them inside write_tx). Such a thread
    builds a fresh map from committed data instead of filling a cache the writer may be replacing.
    """
    return getattr(store._tls, "mode", None) is None and store.readers is not None


def file_map(store: GraphStore) -> dict[str, tuple[str, int, int]]:
    snap = current_snapshot(store)
    if snap is not None:
        return _snap_view(snap, "files", lambda: _build_file_map(store))
    if _unbound_reader(store):
        return _build_file_map(store)
    if store._file_cache is None:
        store._file_cache = _build_file_map(store)
    return store._file_cache


def file_meta_map(store: GraphStore) -> dict[str, tuple[str, str]]:
    snap = current_snapshot(store)
    if snap is not None:
        return _snap_view(snap, "meta", lambda: _build_file_meta(store))
    if _unbound_reader(store):
        return _build_file_meta(store)
    if store._meta_cache is None:
        store._meta_cache = _build_file_meta(store)
    return store._meta_cache


def defs_map(store: GraphStore) -> dict[str, list[tuple[int, str]]]:
    snap = current_snapshot(store)
    if snap is not None:
        return _snap_view(snap, "defs", lambda: _build_defs(store))
    if _unbound_reader(store):
        return _build_defs(store)
    if store._defs_cache is None:
        store._defs_cache = _build_defs(store)
    return store._defs_cache


def name_path_map(store: GraphStore) -> dict[str, list[int]]:
    snap = current_snapshot(store)
    if snap is not None:
        return _snap_view(snap, "names", lambda: _build_names(store))
    if _unbound_reader(store):
        return _build_names(store)
    if store._np_cache is None:
        store._np_cache = _build_names(store)
    return store._np_cache


def symbol_signature(source: bytes | None, sym: ExtractedSymbol, limit: int = 240) -> str:
    """Bounded single-line header signature from pack override or verified source slice."""
    raw = (
        sym.signature
        if sym.signature is not None
        else (
            source[sym.start_byte : sym.body_start].decode("utf-8", "replace")
            if source is not None
            else ""
        )
    )
    compact = " ".join(raw.split())
    return compact[:limit]


def symbol_id(file: str, sym: ExtractedSymbol) -> int:
    digest = hashlib.sha256(f"{file}:{sym.name_path}:{sym.start_byte}".encode()).digest()
    return int.from_bytes(digest[:8]) & _ID_MASK


def ref_id(file: str, ref: ExtractedRef) -> int:
    digest = hashlib.sha256(f"{file}:{ref.target_name}:{ref.start_byte}".encode()).digest()
    return int.from_bytes(digest[:8]) & _ID_MASK


def enclosing_for(symbols: Sequence[ExtractedSymbol], ref: ExtractedRef) -> str | None:
    if ref.in_symbol is None:
        return None
    for s in symbols:
        if (
            s.name_path == ref.in_symbol
            and s.start_byte <= ref.start_byte
            and ref.end_byte <= s.end_byte
        ):
            return ref.in_symbol
    return None


def set_resolved(store: GraphStore, rid: int, target_sid: int | None) -> None:
    with write_tx(store):
        if target_sid is None:
            with write_tx(store):
                conn = current_conn(store)
                conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = false", {"rid": rid})
                conn.execute("MATCH (r:Ref {id: $rid})-[e:USES]->() DELETE e", {"rid": rid})
            return
        if not rows(store, "MATCH (s:Symbol {id: $sid}) RETURN s.id", {"sid": target_sid}):
            raise ValueError(f"set_resolved: unknown symbol id {target_sid}")
        with write_tx(store):
            conn = current_conn(store)
            conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": rid})
            conn.execute(
                "MATCH (r:Ref {id: $rid})-[e:USES]->(s:Symbol) WHERE s.id <> $sid DELETE e",
                {"rid": rid, "sid": target_sid},
            )
            conn.execute(
                "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) MERGE (r)-[:USES]->(s)",
                {"rid": rid, "sid": target_sid},
            )


def replace_file(
    store: GraphStore,
    path: str,
    lang: str,
    sha256: str,
    mtime_ns: int,
    symbols: Sequence[ExtractedSymbol],
    refs: Sequence[ExtractedRef],
    imports: Sequence[ExtractedImport],
    resolve: Callable[[str, ExtractedRef], int | None],
    imports_mapper: Callable[[str], str | None],
) -> None:
    """Atomically replace one file's File/Symbol/Ref nodes and outgoing edges."""
    with write_tx(store):
        source = source_for_file(store, path, sha256)
        size = -1
        if store.root is not None:
            try:
                size = (store.root / path).stat().st_size
            except OSError:
                size = -1
        with write_tx(store):
            conn = current_conn(store)
            invalidate_symbol_cache(store)
            for cache in (store._file_cache, store._ref_cache, store._meta_cache, store._defs_cache):
                if cache is not None:
                    cache.pop(path, None)
            conn.execute(
                "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol)<-[:USES]-(r:Ref) "
                "WHERE r.file <> $p SET r.resolved = false",
                {"p": path},
            )
            conn.execute(
                "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) DETACH DELETE s", {"p": path}
            )
            conn.execute("MATCH (r:Ref {file: $f}) DETACH DELETE r", {"f": path})
            conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
            conn.execute(
                "MERGE (f:File {path: $p}) "
                "SET f.lang = $lang, f.sha256 = $sha, f.mtime_ns = $mt, f.size = $size, "
                "f.indexed_at = $iat, f.imports_json = $ij",
                {
                    "p": path, "lang": lang, "sha": sha256, "mt": mtime_ns,
                    "size": size, "iat": time.time_ns(), "ij": json.dumps([imp.module for imp in imports]),
                },
            )
            sids = [symbol_id(path, s) for s in symbols]
            if store._file_cache is not None:
                store._file_cache[path] = (sha256, mtime_ns, size)
            if store._meta_cache is not None:
                store._meta_cache[path] = (lang, sha256)
            if store._defs_cache is not None:
                store._defs_cache[path] = list(zip(sids, [s.name_path for s in symbols]))
            store._files_gen += 1
            if symbols:
                conn.execute(
                    "UNWIND range(1, size($ids)) AS i CREATE (s:Symbol {"
                    "id: $ids[i], file: $files[i], name_path: $nps[i], kind: $kinds[i], "
                    "start_byte: $sbs[i], end_byte: $ebs[i], body_start: $bss[i], "
                    "body_end: $bes[i], sig_hash: $sigs[i], body_status: $bsts[i], "
                    "signature: CASE WHEN $hdrs[i] = '' THEN NULL ELSE $hdrs[i] END})",
                    {
                        "ids": sids,
                        "files": [path] * len(symbols),
                        "nps": [s.name_path for s in symbols],
                        "kinds": [s.kind for s in symbols],
                        "sbs": [s.start_byte for s in symbols],
                        "ebs": [s.end_byte for s in symbols],
                        "bss": [s.body_start for s in symbols],
                        "bes": [s.body_end for s in symbols],
                        "bsts": [s.body_status for s in symbols],
                        "sigs": [
                            hashlib.sha256(source[s.start_byte : s.body_start]).hexdigest()
                            if source is not None
                            else ""
                            for s in symbols
                        ],
                        "hdrs": [symbol_signature(source, s) for s in symbols],
                    },
                )
                for sid in sids:
                    conn.execute(
                        "MATCH (f:File {path: $p}), (s:Symbol {id: $id}) CREATE (f)-[:DEFINES]->(s)",
                        {"p": path, "id": sid},
                    )
            rids = [ref_id(path, r) for r in refs]
            if refs:
                conn.execute(
                    "UNWIND range(1, size($ids)) AS i CREATE (r:Ref {"
                    "id: $ids[i], file: $files[i], target_name: $tns[i], kind: $kinds[i], "
                    "start_byte: $sbs[i], end_byte: $ebs[i], resolved: false})",
                    {
                        "ids": rids,
                        "files": [path] * len(refs),
                        "tns": [r.target_name for r in refs],
                        "kinds": [r.kind for r in refs],
                        "sbs": [r.start_byte for r in refs],
                        "ebs": [r.end_byte for r in refs],
                    },
                )
            insym_pairs: set[tuple[int, int]] = set()
            for r, rid in zip(refs, rids):
                if r.in_symbol is not None:
                    for s, sid in zip(symbols, sids):
                        if (
                            s.name_path == r.in_symbol
                            and s.start_byte <= r.start_byte
                            and r.end_byte <= s.end_byte
                        ):
                            insym_pairs.add((rid, sid))
                target = resolve(path, r)
                if target is not None:
                    conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": rid})
                    conn.execute(
                        "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) CREATE (r)-[:USES]->(s)",
                        {"rid": rid, "sid": target},
                    )
            for rid, sid in sorted(insym_pairs):
                conn.execute(
                    "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) CREATE (r)-[:IN_SYMBOL]->(s)",
                    {"rid": rid, "sid": sid},
                )
            for imp in imports:
                target_file = imports_mapper(imp.module)
                if target_file is not None:
                    conn.execute(
                        "MATCH (a:File {path: $p}), (b:File {path: $t}) MERGE (a)-[:IMPORTS]->(b)",
                        {"p": path, "t": target_file},
                    )
            if store._ref_cache is not None:
                store._ref_cache[path] = (
                    [
                        [rid, r.target_name, r.kind, r.start_byte, r.end_byte]
                        for r, rid in zip(refs, rids)
                    ],
                    {
                        rid: enc
                        for r, rid in zip(refs, rids)
                        if (enc := enclosing_for(symbols, r)) is not None
                    },
                )


def remove_file(store: GraphStore, path: str) -> None:
    """Remove a File node plus all its Symbols, Refs, and incident edges."""
    with write_tx(store):
        conn = current_conn(store)
        invalidate_symbol_cache(store)
        for cache in (store._file_cache, store._ref_cache, store._meta_cache, store._defs_cache):
            if cache is not None:
                cache.pop(path, None)
        conn.execute(
            "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol)<-[:USES]-(r:Ref) "
            "WHERE r.file <> $p SET r.resolved = false",
            {"p": path},
        )
        conn.execute(
            "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) DETACH DELETE s", {"p": path}
        )
        conn.execute("MATCH (r:Ref {file: $f}) DETACH DELETE r", {"f": path})
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        conn.execute("MATCH (f:File {path: $p}) DETACH DELETE f", {"p": path})
