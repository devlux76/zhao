"""Per-repo SQLite pre-image undo journal, retention and crash recovery.

Each activated repo owns ``<store_path>.journal/journal.db`` -- a sibling
subdirectory of its Ladybug store FILE -- so quarantining a store never touches
undo history. Rows carry the pre-image (``bytes`` or ``NULL`` when the batch
created the file), pre/post SHA-256 revisions and a ``committed`` flag set once
every write landed. Undo restores a batch only while every file still hashes to
its post-image, then runs a targeted ``indexer.index_paths``. Recovery rolls
back in-progress batches before activation reindexes the repo.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from zhao import fsio, paths
from zhao import store as zstore
from zhao.indexer import index_paths
from zhao.plugins import PackRegistry

SCHEMA_VERSION = 3
DEFAULT_MAX_BATCHES = 20
UNDO_ENTRIES_ENV = "ZHAO_UNDO_ENTRIES"

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS undo_entries (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "batch_id TEXT NOT NULL, path TEXT NOT NULL, pre_image BLOB, pre_sha256 TEXT, "
    "post_sha256 TEXT NOT NULL, committed INTEGER NOT NULL DEFAULT 0, "
    "recovery_required INTEGER NOT NULL DEFAULT 0, check_json TEXT, "
    "recorded_at INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS undo_entries_batch ON undo_entries(batch_id)",
    "CREATE INDEX IF NOT EXISTS undo_entries_path ON undo_entries(path, id)",
)
_ROW_COLS = "id, batch_id, path, pre_image, pre_sha256, post_sha256, check_json, recorded_at"


class JournalError(ValueError):
    """Structured journal refusal (``empty_batch`` or ``batch_conflict``)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class Journal:
    """Open journal handle: SQLite connection plus its on-disk location."""

    path: Path
    conn: sqlite3.Connection


@dataclass(frozen=True)
class JournalEntry:
    """One file's pre-image and checked revisions inside a batch."""

    path: str
    post_sha256: str
    pre_image: bytes | None = None
    pre_sha256: str | None = None


@dataclass(frozen=True)
class UndoResult:
    """Result of a peek/undo operation, structured like the rest of the core."""

    ok: bool
    revision: str | None = None
    error_code: str | None = None
    paths: tuple[str, ...] = ()
    batch_id: str | None = None
    created: bool = False
    check: dict[str, Any] | None = None


# --- paths, connection & atomic writes -------------------------------------


def repo_journal_path(store_path: str | Path) -> Path:
    """``<store_path>.journal/journal.db`` for a per-repo store file."""
    store_path = Path(store_path)
    return store_path.with_name(store_path.name + ".journal") / "journal.db"


journal_path = repo_journal_path  # historical spelling


def _db_path(target: str | Path) -> Path:
    """Accept a store file, a ``*.journal`` directory or a journal DB file."""
    path = Path(target)
    if path.name == "journal.db":
        return path
    if path.suffix == ".journal":
        return path / "journal.db"
    return repo_journal_path(path)


def open_journal(target: str | Path) -> Journal:
    """Open/create the per-repo journal and its schema (idempotent)."""
    path = _db_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            conn.execute(statement)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(undo_entries)")}
            if "recovery_required" not in columns:
                conn.execute(
                    "ALTER TABLE undo_entries ADD COLUMN "
                    "recovery_required INTEGER NOT NULL DEFAULT 0"
                )
        if version < 3:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(undo_entries)")}
            if "check_json" not in columns:
                conn.execute("ALTER TABLE undo_entries ADD COLUMN check_json TEXT")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return Journal(path=path, conn=conn)


open_repo_journal = open_journal  # historical spelling


def close_journal(j: Journal) -> None:
    """Close a journal connection deterministically."""
    j.conn.close()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_image(root: str | Path, rel: str) -> bytes | None:
    """Read a contained target; None when it is missing or unreadable."""
    try:
        return fsio.contained_read(root, rel)
    except paths.OutsideRepoError:
        raise
    except OSError:
        return None


def atomic_write(path: Path, data: bytes, *, root: str | Path | None = None) -> None:
    """Replace ``path`` via tmp+fsync+directory-fsync+``os.replace`` (keeps mode).

    Pass ``root`` for zhao-internal writes: the contained-I/O layer re-walks
    ancestors descriptor-relative with ``O_NOFOLLOW`` at write time, so a parent
    directory swapped for an escaping symlink after planning is refused. Without
    ``root`` the historical path-string behaviour is kept (deprecated, tests
    only).
    """
    path = Path(path)
    if root is not None:
        fsio.contained_write(root, path, data)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_remove(
    path: Path, *, root: str | Path | None = None, missing_ok: bool = False
) -> None:
    """Unlink ``path``; with ``root``, traverse ancestors with ``O_NOFOLLOW``."""
    path = Path(path)
    if root is not None:
        fsio.contained_remove(root, path, missing_ok=missing_ok)
        return
    path.unlink(missing_ok=missing_ok)


# --- retention, recording & row helpers ------------------------------------


def max_batches_default() -> int:
    """``ZHAO_UNDO_ENTRIES`` (default 20), clamped to a non-negative int."""
    try:
        value = int(os.environ.get(UNDO_ENTRIES_ENV, str(DEFAULT_MAX_BATCHES)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_BATCHES
    return max(0, value)


def _coerce_entry(item: Any) -> JournalEntry:
    if isinstance(item, JournalEntry):
        return item
    if isinstance(item, Mapping):
        pre = item.get("pre_image")
        pre_sha = item.get("pre_sha256", item.get("pre_revision"))
        post = item.get("post_sha256", item.get("post_revision"))
        return JournalEntry(
            str(item["path"]), str(post),
            None if pre is None else bytes(pre),
            None if pre_sha is None else str(pre_sha),
        )
    path, pre, pre_sha, post = item
    return JournalEntry(
        str(path), str(post),
        None if pre is None else bytes(pre),
        None if pre_sha is None else str(pre_sha),
    )


def _prune(j: Journal, max_batches: int | None) -> int:
    limit = max_batches_default() if max_batches is None else max(0, int(max_batches))
    rows = j.conn.execute(
        "SELECT batch_id FROM undo_entries WHERE committed = 1 GROUP BY batch_id "
        "ORDER BY MIN(id) DESC LIMIT -1 OFFSET ?", (limit,)
    ).fetchall()
    for row in rows:
        j.conn.execute("DELETE FROM undo_entries WHERE batch_id = ?", (row["batch_id"],))
    return len(rows)


def record_batch(
    j: Journal, batch_id: str, entries: Iterable[Any], *,
    committed: bool = True, max_batches: int | None = None,
    check: Mapping[str, Any] | None = None,
) -> int:
    """Record pre-images (write-ahead); committed batches are pruned to retention."""
    items = [_coerce_entry(entry) for entry in entries]
    if not items:
        raise JournalError("empty_batch", "a batch must touch at least one file")
    if j.conn.execute(
        "SELECT 1 FROM undo_entries WHERE batch_id = ? LIMIT 1", (batch_id,)
    ).fetchone() is not None:
        raise JournalError("batch_conflict", f"batch {batch_id!r} already exists")
    now = time.time_ns()
    check_json = json.dumps(check) if check is not None else None
    try:
        j.conn.executemany(
            "INSERT INTO undo_entries (batch_id, path, pre_image, pre_sha256, "
            "post_sha256, committed, check_json, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (batch_id, e.path, None if e.pre_image is None else sqlite3.Binary(e.pre_image),
                 e.pre_sha256, e.post_sha256, 1 if committed else 0, check_json, now)
                for e in items
            ],
        )
        if committed:
            _prune(j, max_batches)
        j.conn.commit()
    except BaseException:
        j.conn.rollback()
        raise
    return len(items)


def commit_batch(j: Journal, batch_id: str, *, max_batches: int | None = None) -> bool:
    """Mark a write-ahead batch committed and prune old committed batches."""
    cursor = j.conn.execute(
        "UPDATE undo_entries SET committed = 1 WHERE batch_id = ?", (batch_id,)
    )
    j.conn.commit()
    if cursor.rowcount == 0:
        return False
    _prune(j, max_batches)
    j.conn.commit()
    return True


def delete_batch(j: Journal, batch_id: str) -> bool:
    """Drop every row of ``batch_id`` (used after a clean rollback)."""
    cursor = j.conn.execute("DELETE FROM undo_entries WHERE batch_id = ?", (batch_id,))
    j.conn.commit()
    return cursor.rowcount > 0


def _row_for_path(j: Journal, path: str) -> sqlite3.Row | None:
    return j.conn.execute(
        f"SELECT {_ROW_COLS} FROM undo_entries WHERE path = ? AND committed = 1 "
        "ORDER BY id DESC LIMIT 1", (path,)
    ).fetchone()


def _rows_for_batch(j: Journal, batch_id: str) -> list[sqlite3.Row]:
    return j.conn.execute(
        f"SELECT {_ROW_COLS} FROM undo_entries WHERE batch_id = ? AND committed = 1 "
        "ORDER BY id", (batch_id,)
    ).fetchall()


def batch_paths(j: Journal, batch_id: str) -> tuple[str, ...]:
    """Journal-listed paths of a committed batch (metadata only, no file reads)."""
    return tuple(row["path"] for row in _rows_for_batch(j, batch_id))


def pending_rows_for_paths(j: Journal, paths: Iterable[str]) -> list[sqlite3.Row]:
    """Uncommitted rows blocking new writes to any of ``paths`` (metadata only)."""
    rels = list(dict.fromkeys(str(p) for p in paths))
    if not rels:
        return []
    placeholders = ",".join("?" for _ in rels)
    return j.conn.execute(
        "SELECT batch_id, path, recovery_required FROM undo_entries "
        f"WHERE committed = 0 AND path IN ({placeholders}) ORDER BY id",
        rels,
    ).fetchall()


def _clear_recovery_flag(j: Journal, batch_id: str) -> None:
    """Clear the recovery-required marker once a flagged batch is resolved."""
    j.conn.execute(
        "UPDATE undo_entries SET recovery_required = 0 WHERE batch_id = ?", (batch_id,)
    )


def _check_from_row(row: sqlite3.Row) -> dict[str, Any] | None:
    """Decode a row's stored check result, or None when absent/corrupt."""
    raw = row["check_json"]
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _retain_disk(store: Any, data: bytes | None) -> None:
    """Keep bytes about to be overwritten while a live reader may still index them."""
    if store is not None and data is not None:
        zstore.retain_version(store, data)


def _check_row(row: sqlite3.Row, root: Path) -> tuple[Path, bytes] | None:
    target = root / row["path"]
    disk = _read_image(root, row["path"])
    if disk is None or sha256_bytes(disk) != row["post_sha256"]:
        return None
    return target, disk


def _reindex(root: Path, store: Any, paths: Sequence[str], reg: PackRegistry | None) -> None:
    if store is not None and paths:
        index_paths(root, store, list(dict.fromkeys(paths)), pack_registry=reg)


# --- peek & undo -----------------------------------------------------------


def peek_last(j: Journal, root: str | Path, path: str) -> UndoResult:
    """Read-only preview of :func:`undo_last` (same gates, no mutation)."""
    row = _row_for_path(j, path)
    if row is None:
        return UndoResult(ok=False, error_code="unknown_target")
    if _check_row(row, Path(root)) is None:
        return UndoResult(ok=False, error_code="stale_revision")
    return UndoResult(
        ok=True, revision=row["pre_sha256"], batch_id=row["batch_id"],
        created=row["pre_image"] is None, check=_check_from_row(row),
    )


def peek_batch(j: Journal, root: str | Path, batch_id: str) -> UndoResult:
    """Read-only preview of :func:`undo_batch`; any changed file refuses."""
    rows = _rows_for_batch(j, batch_id)
    if not rows:
        return UndoResult(ok=False, error_code="unknown_target")
    root_path = Path(root)
    if any(_check_row(row, root_path) is None for row in rows):
        return UndoResult(ok=False, error_code="stale_revision")
    return UndoResult(
        ok=True, batch_id=batch_id, paths=tuple(r["path"] for r in rows),
        check=_check_from_row(rows[0]),
    )


def undo_last(
    j: Journal, root: str | Path, path: str, *,
    store: Any = None, pack_registry: PackRegistry | None = None,
) -> UndoResult:
    """Restore the newest committed pre-image for ``path``, or refuse."""
    root_path = Path(root)
    row = _row_for_path(j, path)
    if row is None:
        return UndoResult(ok=False, error_code="unknown_target")
    try:
        checked = _check_row(row, root_path)
    except paths.OutsideRepoError:
        return UndoResult(ok=False, error_code="outside_active_root")
    if checked is None:
        return UndoResult(ok=False, error_code="stale_revision")
    target, _post = checked
    _retain_disk(store, _post)
    pre_image = row["pre_image"]
    try:
        if pre_image is None:
            atomic_remove(target, root=root_path)
        else:
            atomic_write(target, bytes(pre_image), root=root_path)
    except OSError:
        return UndoResult(ok=False, error_code="write_failed")
    _clear_recovery_flag(j, row["batch_id"])
    j.conn.execute("DELETE FROM undo_entries WHERE id = ?", (row["id"],))
    j.conn.commit()
    _reindex(root_path, store, [row["path"]], pack_registry)
    return UndoResult(
        ok=True, revision=row["pre_sha256"], paths=(row["path"],),
        batch_id=row["batch_id"], created=pre_image is None,
        check=_check_from_row(row),
    )


def undo_batch(
    j: Journal, root: str | Path, batch_id: str, *,
    store: Any = None, pack_registry: PackRegistry | None = None,
) -> UndoResult:
    """Restore every file of a batch, all-or-nothing (reverse row order)."""
    root_path = Path(root)
    rows = _rows_for_batch(j, batch_id)
    if not rows:
        return UndoResult(ok=False, error_code="unknown_target")
    checked: list[tuple[sqlite3.Row, Path, bytes]] = []
    for row in rows:
        try:
            item = _check_row(row, root_path)
        except paths.OutsideRepoError:
            return UndoResult(ok=False, error_code="outside_active_root")
        if item is None:
            return UndoResult(ok=False, error_code="stale_revision")
        checked.append((row, item[0], item[1]))
    written: list[tuple[Path, bytes]] = []
    error_code: str | None = None
    try:
        for row, target, post in reversed(checked):
            if _read_image(root_path, row["path"]) != post:
                error_code = "stale_revision"
                break
            _retain_disk(store, post)
            if row["pre_image"] is None:
                atomic_remove(target, root=root_path)
            else:
                atomic_write(target, bytes(row["pre_image"]), root=root_path)
            written.append((target, post))
    except paths.OutsideRepoError:
        error_code = "outside_active_root"
    except OSError:
        error_code = "write_failed"
    if error_code is not None:
        for target, post in reversed(written):
            try:
                atomic_write(target, post, root=root_path)
            except OSError:
                error_code = "rollback_failed"
                break
        return UndoResult(ok=False, error_code=error_code)
    _clear_recovery_flag(j, batch_id)
    j.conn.executemany("DELETE FROM undo_entries WHERE id = ?", [(r["id"],) for r in rows])
    j.conn.commit()
    touched = tuple(dict.fromkeys(row["path"] for row in rows))
    _reindex(root_path, store, touched, pack_registry)
    return UndoResult(
        ok=True, paths=touched, batch_id=batch_id, check=_check_from_row(rows[0])
    )


# --- startup recovery ------------------------------------------------------


def _rollback_uncommitted(
    j: Journal, rows: Sequence[sqlite3.Row], root: Path, store: Any = None
) -> tuple[list[int], list[int], list[int]]:
    rolled_ids: list[int] = []
    failed_ids: list[int] = []
    unknown_ids: list[int] = []
    for row in rows:
        target = root / row["path"]
        try:
            disk = _read_image(root, row["path"])
        except paths.OutsideRepoError:
            failed_ids.append(row["id"])
            continue
        pre_image = None if row["pre_image"] is None else bytes(row["pre_image"])
        if disk is None:
            if pre_image is None:
                # The created file is already gone: provably back to pre-image.
                rolled_ids.append(row["id"])
            else:
                unknown_ids.append(row["id"])
            continue
        if pre_image is not None and disk == pre_image:
            rolled_ids.append(row["id"])
            continue
        if sha256_bytes(disk) != row["post_sha256"]:
            unknown_ids.append(row["id"])
            continue
        _retain_disk(store, disk)
        try:
            if pre_image is None:
                atomic_remove(target, root=root)
            else:
                atomic_write(target, pre_image, root=root)
        except (OSError, paths.OutsideRepoError):
            failed_ids.append(row["id"])
        else:
            rolled_ids.append(row["id"])
    return rolled_ids, failed_ids, unknown_ids


def recover_on_activate(
    journal_path_in: str | Path, root: str | Path, *,
    store: Any = None, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Roll back interrupted writes before activation reindexes the repo."""
    path = _db_path(journal_path_in)
    summary: dict[str, Any] = {"recovered": 0, "dropped": 0, "failed": 0, "reindexed": []}
    if not path.is_file():
        return summary
    j = open_journal(path)
    root_path = Path(root)
    try:
        all_rows = j.conn.execute(
            f"SELECT {_ROW_COLS}, committed FROM undo_entries ORDER BY id"
        ).fetchall()
        pending: dict[str, list[sqlite3.Row]] = {}
        committed: list[sqlite3.Row] = []
        for row in all_rows:
            if row["committed"]:
                committed.append(row)
            else:
                pending.setdefault(row["batch_id"], []).append(row)
        touched: list[str] = []
        drop_ids: list[int] = []
        flagged: set[str] = set()
        unknown = 0
        for batch_id, rows in pending.items():
            rolled_ids, failed_ids, unknown_ids = _rollback_uncommitted(j, rows, root_path, store=store)
            rolled_set = set(rolled_ids)
            summary["recovered"] += len(rolled_ids)
            drop_ids.extend(rolled_ids)
            touched.extend(row["path"] for row in rows if row["id"] in rolled_set)
            if failed_ids:
                summary["failed"] += 1
            if failed_ids or unknown_ids:
                flagged.add(batch_id)
                unknown += len(unknown_ids)
            else:
                _clear_recovery_flag(j, batch_id)
        for row in committed:
            try:
                disk = _read_image(root_path, row["path"])
            except paths.OutsideRepoError:
                continue
            if disk is None:
                if row["pre_image"] is None:
                    drop_ids.append(row["id"])
            elif row["pre_image"] is not None and sha256_bytes(disk) == row["pre_sha256"]:
                drop_ids.append(row["id"])
        if unknown:
            summary["unknown"] = unknown
        if flagged:
            j.conn.executemany(
                "UPDATE undo_entries SET recovery_required = 1 WHERE batch_id = ?",
                [(batch_id,) for batch_id in flagged],
            )
        if drop_ids:
            j.conn.executemany("DELETE FROM undo_entries WHERE id = ?", [(i,) for i in drop_ids])
            summary["dropped"] = len(drop_ids)
        j.conn.commit()
        _reindex(root_path, store, touched, pack_registry)
        summary["reindexed"] = list(dict.fromkeys(touched))
    finally:
        j.conn.close()
    return summary


__all__ = [
    "SCHEMA_VERSION", "DEFAULT_MAX_BATCHES", "UNDO_ENTRIES_ENV", "JournalError",
    "Journal", "JournalEntry", "UndoResult", "repo_journal_path", "journal_path",
    "open_journal", "open_repo_journal", "close_journal", "sha256_bytes", "atomic_write",
    "atomic_remove",
    "max_batches_default", "record_batch", "commit_batch", "delete_batch",
    "batch_paths", "peek_last", "peek_batch", "undo_last", "undo_batch",
    "recover_on_activate",
]