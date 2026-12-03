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

import errno
import hashlib
import os
import sqlite3
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from zhao.indexer import index_paths
from zhao.plugins import PackRegistry

SCHEMA_VERSION = 1
DEFAULT_MAX_BATCHES = 20
UNDO_ENTRIES_ENV = "ZHAO_UNDO_ENTRIES"

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS undo_entries (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "batch_id TEXT NOT NULL, path TEXT NOT NULL, pre_image BLOB, pre_sha256 TEXT, "
    "post_sha256 TEXT NOT NULL, committed INTEGER NOT NULL DEFAULT 0, "
    "recorded_at INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS undo_entries_batch ON undo_entries(batch_id)",
    "CREATE INDEX IF NOT EXISTS undo_entries_path ON undo_entries(path, id)",
)
_ROW_COLS = "id, batch_id, path, pre_image, pre_sha256, post_sha256, recorded_at"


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


def _read_image(target: Path) -> bytes | None:
    try:
        return target.read_bytes()
    except OSError:
        return None


def _contained_parts(root: str | Path, path: str | Path) -> tuple[Path, tuple[str, ...]]:
    """Split ``path`` into root-relative components without resolving symlinks.

    ``root`` and ``path`` are made absolute lexically (``abspath``) only; any
    component that would escape the root, including ``..``, is refused before a
    descriptor is opened. The caller then walks the components with
    ``O_NOFOLLOW`` so a symlinked ancestor cannot redirect the write.
    """
    root_abs = Path(os.path.abspath(root))
    target_abs = Path(os.path.abspath(path))
    try:
        rel = target_abs.relative_to(root_abs)
    except ValueError as exc:
        raise PermissionError(
            errno.EACCES, "refusing to write outside the active root", str(path)
        ) from exc
    parts = rel.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PermissionError(
            errno.EACCES, "refusing to write outside the active root", str(path)
        )
    return root_abs, parts


def _open_contained_parent(root: Path, parts: Sequence[str], *, create: bool) -> int:
    """Open ``parts[:-1]`` under ``root`` with ``O_NOFOLLOW`` traversal.

    Returns a directory fd for the target's parent. Missing directories are
    created relative to the already-open parent fd (never through a path
    string), so a symlinked component is refused with ``ELOOP`` instead of
    being followed.
    """
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=directory)
                except FileExistsError:
                    pass
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def atomic_write(path: Path, data: bytes, *, root: str | Path | None = None) -> None:
    """Replace ``path`` via tmp+fsync+``os.replace``, preserving mode bits.

    Pass ``root`` for zhao-internal writes: ancestors are re-validated and
    traversed descriptor-relative with ``O_NOFOLLOW`` at write time, so a
    parent directory swapped for an escaping symlink after planning is refused.
    Without ``root`` the historical path-string behaviour is kept.
    """
    path = Path(path)
    if root is None:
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
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        return

    root_abs, parts = _contained_parts(root, path)
    parent = _open_contained_parent(root_abs, parts, create=True)
    tmp_name = f".zhao-{uuid.uuid4().hex}.tmp"
    try:
        try:
            existing = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            mode = None
        else:
            mode = stat.S_IMODE(existing.st_mode) if stat.S_ISREG(existing.st_mode) else None
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                if mode is not None:
                    os.fchmod(fh.fileno(), mode)
                os.fsync(fh.fileno())
            os.replace(tmp_name, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=parent)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(parent)


def atomic_remove(
    path: Path, *, root: str | Path | None = None, missing_ok: bool = False
) -> None:
    """Unlink ``path``; with ``root``, traverse ancestors with ``O_NOFOLLOW``."""
    path = Path(path)
    if root is None:
        path.unlink(missing_ok=missing_ok)
        return
    root_abs, parts = _contained_parts(root, path)
    try:
        parent = _open_contained_parent(root_abs, parts, create=False)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    try:
        os.unlink(parts[-1], dir_fd=parent)
    except FileNotFoundError:
        if not missing_ok:
            raise
    finally:
        os.close(parent)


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
    try:
        j.conn.executemany(
            "INSERT INTO undo_entries (batch_id, path, pre_image, pre_sha256, "
            "post_sha256, committed, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (batch_id, e.path, None if e.pre_image is None else sqlite3.Binary(e.pre_image),
                 e.pre_sha256, e.post_sha256, 1 if committed else 0, now)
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
    return tuple(
        row["path"]
        for row in j.conn.execute(
            "SELECT path FROM undo_entries WHERE batch_id = ? AND committed = 1 ORDER BY id",
            (batch_id,),
        )
    )


def _check_row(row: sqlite3.Row, root: Path) -> tuple[Path, bytes] | None:
    target = root / row["path"]
    disk = _read_image(target)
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
        created=row["pre_image"] is None,
    )


def peek_batch(j: Journal, root: str | Path, batch_id: str) -> UndoResult:
    """Read-only preview of :func:`undo_batch`; any changed file refuses."""
    rows = _rows_for_batch(j, batch_id)
    if not rows:
        return UndoResult(ok=False, error_code="unknown_target")
    root_path = Path(root)
    if any(_check_row(row, root_path) is None for row in rows):
        return UndoResult(ok=False, error_code="stale_revision")
    return UndoResult(ok=True, batch_id=batch_id, paths=tuple(r["path"] for r in rows))


def undo_last(
    j: Journal, root: str | Path, path: str, *,
    store: Any = None, pack_registry: PackRegistry | None = None,
) -> UndoResult:
    """Restore the newest committed pre-image for ``path``, or refuse."""
    root_path = Path(root)
    row = _row_for_path(j, path)
    if row is None:
        return UndoResult(ok=False, error_code="unknown_target")
    checked = _check_row(row, root_path)
    if checked is None:
        return UndoResult(ok=False, error_code="stale_revision")
    target, _post = checked
    pre_image = row["pre_image"]
    try:
        if pre_image is None:
            atomic_remove(target, root=root_path)
        else:
            atomic_write(target, bytes(pre_image), root=root_path)
    except OSError:
        return UndoResult(ok=False, error_code="write_failed")
    j.conn.execute("DELETE FROM undo_entries WHERE id = ?", (row["id"],))
    j.conn.commit()
    _reindex(root_path, store, [row["path"]], pack_registry)
    return UndoResult(
        ok=True, revision=row["pre_sha256"], paths=(row["path"],),
        batch_id=row["batch_id"], created=pre_image is None,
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
        item = _check_row(row, root_path)
        if item is None:
            return UndoResult(ok=False, error_code="stale_revision")
        checked.append((row, item[0], item[1]))
    written: list[tuple[Path, bytes]] = []
    error_code: str | None = None
    try:
        for row, target, post in reversed(checked):
            if _read_image(target) != post:
                error_code = "stale_revision"
                break
            if row["pre_image"] is None:
                atomic_remove(target, root=root_path)
            else:
                atomic_write(target, bytes(row["pre_image"]), root=root_path)
            written.append((target, post))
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
    j.conn.executemany("DELETE FROM undo_entries WHERE id = ?", [(r["id"],) for r in rows])
    j.conn.commit()
    touched = tuple(dict.fromkeys(row["path"] for row in rows))
    _reindex(root_path, store, touched, pack_registry)
    return UndoResult(ok=True, paths=touched, batch_id=batch_id)


# --- startup recovery ------------------------------------------------------


def _rollback_uncommitted(j: Journal, rows: Sequence[sqlite3.Row], root: Path) -> tuple[int, bool]:
    rolled, failed = 0, False
    for row in rows:
        target = root / row["path"]
        disk = _read_image(target)
        if disk is None:
            continue
        try:
            if row["pre_image"] is None:
                if sha256_bytes(disk) == row["post_sha256"]:
                    atomic_remove(target, root=root)
                    rolled += 1
            elif sha256_bytes(disk) == row["post_sha256"]:
                atomic_write(target, bytes(row["pre_image"]), root=root)
                rolled += 1
        except OSError:
            failed = True
    return rolled, failed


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
        for rows in pending.values():
            rolled, failed = _rollback_uncommitted(j, rows, root_path)
            summary["recovered"] += rolled
            if failed:
                summary["failed"] += 1
                continue
            drop_ids.extend(row["id"] for row in rows)
            touched.extend(row["path"] for row in rows if rolled)
        for row in committed:
            disk = _read_image(root_path / row["path"])
            if disk is None:
                if row["pre_image"] is None:
                    drop_ids.append(row["id"])
            elif row["pre_image"] is not None and sha256_bytes(disk) == row["pre_sha256"]:
                drop_ids.append(row["id"])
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