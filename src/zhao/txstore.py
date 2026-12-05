"""Transaction store: per-repo SQLite state for staged transactions.

Lives beside the journal as ``<store_path>.journal/tx.db`` (spec §6.6). It
holds the op log, pinned base revisions, staged blobs, the read set and the
intent registry. Stdlib only.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Iterable
from typing import Any


SCHEMA_VERSION = 1
ISOLATIONS = ("snapshot", "serializable")
_STATES = ("open", "committed", "aborted", "expired")
RETAIN_SECONDS = 24 * 3600
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS txs (
        tx TEXT PRIMARY KEY,
        isolation TEXT NOT NULL,
        label TEXT,
        base_gen INTEGER NOT NULL,
        epoch TEXT NOT NULL,
        created REAL NOT NULL,
        last_used REAL NOT NULL,
        ended REAL,
        state TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pins (
        tx TEXT NOT NULL,
        path TEXT NOT NULL,
        base_sha TEXT,
        base_exists INTEGER NOT NULL,
        base_bytes BLOB,
        staged_exists INTEGER NOT NULL,
        staged_bytes BLOB,
        PRIMARY KEY (tx, path)
    )""",
    """CREATE TABLE IF NOT EXISTS ops (
        tx TEXT NOT NULL,
        op_index INTEGER NOT NULL,
        tool TEXT NOT NULL,
        args_json TEXT NOT NULL,
        paths_json TEXT NOT NULL,
        read_names_json TEXT NOT NULL,
        PRIMARY KEY (tx, op_index)
    )""",
    """CREATE TABLE IF NOT EXISTS reads (
        tx TEXT NOT NULL,
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY (tx, kind, value)
    )""",
    "CREATE INDEX IF NOT EXISTS txs_state ON txs (state)",
)


def _now() -> float:
    return time.time()


class TxError(Exception):
    """A transaction-store failure. ``code`` is the stable machine error."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


@dataclass(frozen=True)
class TxInfo:
    """One transaction's metadata (no staged content)."""

    tx: str
    isolation: str
    label: str | None
    base_gen: int
    epoch: str
    created: float
    last_used: float
    state: str


@dataclass(frozen=True)
class TxStore:
    """Handle returned by :func:`open_txstore`."""

    path: Path
    conn: sqlite3.Connection
    # One connection shared by the server's worker threads: every public call holds this lock.
    lock: threading.RLock = field(default_factory=threading.RLock, compare=False)


def _locked(fn: Any) -> Any:
    """Serialize a public tx-store call on the handle's lock (the connection is shared)."""

    @functools.wraps(fn)
    def wrapper(ts: TxStore, *args: Any, **kwargs: Any) -> Any:
        with ts.lock:
            return fn(ts, *args, **kwargs)

    return wrapper


def _env_number(name: str, default: float, cast: Any) -> Any:
    """Parse a positive number from the environment; bad values use ``default``."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = cast(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


def idle_ttl() -> float:
    """Idle seconds before an open tx expires (``ZHAO_TX_IDLE_TTL``)."""
    return float(_env_number("ZHAO_TX_IDLE_TTL", 1800.0, float))


def max_bytes() -> int:
    """Staged-bytes cap per tx (``ZHAO_TX_MAX_BYTES``)."""
    return int(_env_number("ZHAO_TX_MAX_BYTES", 64 * 1024 * 1024, int))


def max_open() -> int:
    """Open txs allowed per repo (``ZHAO_MAX_OPEN_TX``)."""
    return int(_env_number("ZHAO_MAX_OPEN_TX", 256, int))


def tx_db_path(store_path: str | Path) -> Path:
    """``<store_path>.journal/tx.db`` for a per-repo store file."""
    store_path = Path(store_path)
    return store_path.with_name(store_path.name + ".journal") / "tx.db"


def open_txstore(store_path: str | Path) -> TxStore:
    """Open/create the per-repo tx store and its schema (idempotent)."""
    path = tx_db_path(store_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise TxError("schema_too_new", str(version))
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return TxStore(path=path, conn=conn)


@_locked
def close_txstore(ts: TxStore) -> None:
    """Close a tx store connection deterministically."""
    ts.conn.close()


def _write(ts: TxStore) -> sqlite3.Connection:
    """Open a write block that takes the write lock up front (use with ``with conn:``)."""
    if not ts.conn.in_transaction:
        ts.conn.execute("BEGIN IMMEDIATE")
    return ts.conn


def _row_info(row: sqlite3.Row) -> TxInfo:
    return TxInfo(
        tx=row["tx"],
        isolation=row["isolation"],
        label=row["label"],
        base_gen=row["base_gen"],
        epoch=row["epoch"],
        created=row["created"],
        last_used=row["last_used"],
        state=row["state"],
    )


def _fetch(ts: TxStore, tx: str) -> sqlite3.Row:
    row = ts.conn.execute("SELECT * FROM txs WHERE tx = ?", (tx,)).fetchone()
    if row is None:
        raise TxError("unknown_tx", tx)
    return row


def _touch(conn: sqlite3.Connection, tx: str, now: float) -> None:
    conn.execute("UPDATE txs SET last_used = ? WHERE tx = ?", (now, tx))


@_locked
def get(ts: TxStore, tx: str, *, now: float | None = None) -> TxInfo:
    """Return a tx; raise ``unknown_tx`` or ``tx_<state>`` when it is not live."""
    now = _now() if now is None else now
    row = _fetch(ts, tx)
    if row["state"] == "open" and now - row["last_used"] > idle_ttl():
        conn = _write(ts)
        with conn:
            conn.execute(
                "UPDATE txs SET state = 'expired', ended = ? WHERE tx = ? AND state = 'open'",
                (now, tx),
            )
        raise TxError("tx_expired", tx)
    if row["state"] != "open":
        raise TxError("tx_" + row["state"], tx)
    return _row_info(row)


@_locked
def begin(
    ts: TxStore,
    *,
    isolation: str = "snapshot",
    label: str | None = None,
    base_gen: int,
    epoch: str,
    now: float | None = None,
) -> TxInfo:
    """Start a transaction; the token is 128-bit and unguessable."""
    if isolation not in ISOLATIONS:
        raise TxError("invalid_arguments", f"isolation {isolation!r}")
    now = _now() if now is None else now
    tx = "t_" + secrets.token_hex(16)
    conn = _write(ts)
    with conn:
        (open_count,) = conn.execute("SELECT COUNT(*) FROM txs WHERE state = 'open'").fetchone()
        if open_count >= max_open():
            raise TxError("busy", f"{open_count} open transactions")
        conn.execute(
            "INSERT INTO txs (tx, isolation, label, base_gen, epoch, created, last_used, ended, state)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'open')",
            (tx, isolation, label, int(base_gen), epoch, now, now),
        )
    return TxInfo(
        tx=tx,
        isolation=isolation,
        label=label,
        base_gen=int(base_gen),
        epoch=epoch,
        created=now,
        last_used=now,
        state="open",
    )


@_locked
def touch(ts: TxStore, tx: str, now: float | None = None) -> None:
    """Record activity on an open tx."""
    now = _now() if now is None else now
    get(ts, tx, now=now)
    conn = _write(ts)
    with conn:
        _touch(conn, tx, now)


@_locked
def pin_file(
    ts: TxStore, tx: str, path: str, base_bytes: bytes | None, *, now: float | None = None
) -> tuple[str | None, bytes | None]:
    """Pin a path at first touch; later calls are no-ops. Returns (base_sha, base_bytes)."""
    now = _now() if now is None else now
    get(ts, tx, now=now)
    conn = _write(ts)
    with conn:
        _touch(conn, tx, now)
        row = conn.execute(
            "SELECT base_sha, base_bytes FROM pins WHERE tx = ? AND path = ?", (tx, path)
        ).fetchone()
        if row is not None:
            return row["base_sha"], row["base_bytes"]
        base_sha = None if base_bytes is None else hashlib.sha256(base_bytes).hexdigest()
        exists = int(base_bytes is not None)
        conn.execute(
            "INSERT INTO pins (tx, path, base_sha, base_exists, base_bytes,"
            " staged_exists, staged_bytes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tx, path, base_sha, exists, base_bytes, exists, base_bytes),
        )
        return base_sha, base_bytes


@_locked
def set_staged(
    ts: TxStore, tx: str, path: str, staged: bytes | None, *, now: float | None = None
) -> None:
    """Stage content for a pinned path (None = deleted); enforces the tx byte cap."""
    now = _now() if now is None else now
    get(ts, tx, now=now)
    limit = max_bytes()
    conn = _write(ts)
    with conn:
        if conn.execute(
            "SELECT 1 FROM pins WHERE tx = ? AND path = ?", (tx, path)
        ).fetchone() is None:
            raise TxError("not_pinned", path)
        (others,) = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(staged_bytes)), 0) FROM pins"
            " WHERE tx = ? AND path <> ? AND staged_exists = 1",
            (tx, path),
        ).fetchone()
        size = 0 if staged is None else len(staged)
        if others + size > limit:
            raise TxError("tx_too_large", f"{others + size} > {limit} bytes")
        conn.execute(
            "UPDATE pins SET staged_exists = ?, staged_bytes = ? WHERE tx = ? AND path = ?",
            (int(staged is not None), staged, tx, path),
        )
        _touch(conn, tx, now)


@_locked
def files(ts: TxStore, tx: str) -> dict[str, tuple[str | None, bytes | None, bytes | None]]:
    """``{path: (base_sha, base_bytes, staged_bytes)}``; works for any state (diffs stay readable)."""
    rows = ts.conn.execute(
        "SELECT path, base_sha, base_bytes, staged_exists, staged_bytes"
        " FROM pins WHERE tx = ? ORDER BY path",
        (tx,),
    ).fetchall()
    return {
        row["path"]: (
            row["base_sha"],
            row["base_bytes"],
            row["staged_bytes"] if row["staged_exists"] else None,
        )
        for row in rows
    }


@_locked
def add_op(
    ts: TxStore,
    tx: str,
    tool: str,
    args: dict[str, Any],
    paths: list[str],
    read_names: list[str],
    *,
    now: float | None = None,
) -> int:
    """Append an op to the tx log; returns its 0-based index."""
    now = _now() if now is None else now
    get(ts, tx, now=now)
    conn = _write(ts)
    with conn:
        (index,) = conn.execute("SELECT COUNT(*) FROM ops WHERE tx = ?", (tx,)).fetchone()
        conn.execute(
            "INSERT INTO ops (tx, op_index, tool, args_json, paths_json, read_names_json)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                tx,
                index,
                tool,
                json.dumps(args),
                json.dumps(list(paths)),
                json.dumps(list(read_names)),
            ),
        )
        _touch(conn, tx, now)
    return index


@_locked
def ops(ts: TxStore, tx: str) -> list[dict[str, Any]]:
    """The tx op log in staging order."""
    rows = ts.conn.execute(
        "SELECT op_index, tool, args_json, paths_json, read_names_json"
        " FROM ops WHERE tx = ? ORDER BY op_index",
        (tx,),
    ).fetchall()
    return [
        {
            "op_index": row["op_index"],
            "tool": row["tool"],
            "args": json.loads(row["args_json"]),
            "paths": json.loads(row["paths_json"]),
            "read_names": json.loads(row["read_names_json"]),
        }
        for row in rows
    ]


@_locked
def add_reads(
    ts: TxStore,
    tx: str,
    paths: Iterable[str] = (),
    names: Iterable[str] = (),
    *,
    now: float | None = None,
) -> None:
    """Add to the tx read set (paths and symbol names); duplicates are ignored."""
    now = _now() if now is None else now
    get(ts, tx, now=now)
    rows = [(tx, "path", p) for p in paths] + [(tx, "name", n) for n in names]
    conn = _write(ts)
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO reads (tx, kind, value) VALUES (?, ?, ?)", rows
        )
        _touch(conn, tx, now)


@_locked
def reads(ts: TxStore, tx: str) -> tuple[frozenset[str], frozenset[str]]:
    """Deduplicated ``(paths, names)`` read set of a tx."""
    rows = ts.conn.execute(
        "SELECT kind, value FROM reads WHERE tx = ?", (tx,)
    ).fetchall()
    paths = frozenset(row["value"] for row in rows if row["kind"] == "path")
    names = frozenset(row["value"] for row in rows if row["kind"] == "name")
    return paths, names


@_locked
def set_state(ts: TxStore, tx: str, state: str, *, now: float | None = None) -> None:
    """Move an open tx to a terminal state (or back to open after a failed commit)."""
    if state not in _STATES:
        raise TxError("invalid_arguments", f"state {state!r}")
    now = _now() if now is None else now
    get(ts, tx, now=now)
    conn = _write(ts)
    with conn:
        conn.execute(
            "UPDATE txs SET state = ?, ended = ? WHERE tx = ?",
            (state, None if state == "open" else now, tx),
        )


@_locked
def set_base_gen(ts: TxStore, tx: str, gen: int, *, now: float | None = None) -> None:
    """Re-base an open tx on a newer generation (after a rebase)."""
    now = _now() if now is None else now
    get(ts, tx, now=now)
    conn = _write(ts)
    with conn:
        conn.execute("UPDATE txs SET base_gen = ? WHERE tx = ?", (int(gen), tx))
        _touch(conn, tx, now)


@_locked
def rebase_reset(
    ts: TxStore,
    tx: str,
    *,
    base_gen: int,
    epoch: str,
    pins: dict[str, bytes | None],
    staged: dict[str, bytes | None],
    now: float | None = None,
) -> None:
    """Replace an open tx's pins and staged blobs and re-base it, in one write block."""
    now = _now() if now is None else now
    get(ts, tx, now=now)
    conn = _write(ts)
    with conn:
        conn.execute("DELETE FROM pins WHERE tx = ?", (tx,))
        for path, base in pins.items():
            staged_bytes = staged.get(path, base)
            conn.execute(
                "INSERT INTO pins (tx, path, base_sha, base_exists, base_bytes,"
                " staged_exists, staged_bytes) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    tx,
                    path,
                    None if base is None else hashlib.sha256(base).hexdigest(),
                    int(base is not None),
                    base,
                    int(staged_bytes is not None),
                    staged_bytes,
                ),
            )
        conn.execute(
            "UPDATE txs SET base_gen = ?, epoch = ? WHERE tx = ?", (int(base_gen), epoch, tx)
        )
        _touch(conn, tx, now)


@_locked
def sweep(ts: TxStore, now: float | None = None) -> list[str]:
    """Expire idle open txs, delete txs that ended over 24 h ago; return newly expired ids."""
    now = _now() if now is None else now
    ttl = idle_ttl()
    conn = _write(ts)
    with conn:
        expired = [
            row["tx"]
            for row in conn.execute(
                "SELECT tx FROM txs WHERE state = 'open' AND ? - last_used > ?", (now, ttl)
            ).fetchall()
        ]
        conn.executemany(
            "UPDATE txs SET state = 'expired', ended = ? WHERE tx = ?",
            [(now, tx) for tx in expired],
        )
        cutoff = now - RETAIN_SECONDS
        old = [
            (row["tx"],)
            for row in conn.execute(
                "SELECT tx FROM txs WHERE state <> 'open' AND ended < ?", (cutoff,)
            ).fetchall()
        ]
        for table in ("pins", "ops", "reads", "txs"):
            conn.executemany(f"DELETE FROM {table} WHERE tx = ?", old)
    return expired


@_locked
def open_txs(ts: TxStore) -> list[TxInfo]:
    """All open transactions, oldest first."""
    rows = ts.conn.execute(
        "SELECT * FROM txs WHERE state = 'open' ORDER BY created, tx"
    ).fetchall()
    return [_row_info(row) for row in rows]
