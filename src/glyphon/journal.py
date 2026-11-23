"""SQLite undo journal (m2.md §3.2): one pre-image stack per file.

The journal is a plain sqlite3 database at ``<store_dir>/journal.db`` where
``store_dir`` is the directory holding the Ladybug store file. It never opens
a second Ladybug handle (two handles on one store corrupt it).

Undo is a validated transaction: a batch may only be undone while the file is
still at its recorded post-image revision. Successful undo pops that entry so
repeated undo walks the per-file stack backwards. Atomic writes are shared
with the write API so both paths replace the directory entry (tmp + rename),
never modify the original inode in place.
"""

import hashlib
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Journal:
    """Open journal handle: sqlite3 connection plus its on-disk location."""

    path: Path
    conn: sqlite3.Connection


@dataclass(frozen=True)
class UndoResult:
    """m2.md §3.2 resolved shape (no-history ⇒ unknown_target)."""

    ok: bool
    revision: str | None = None
    error_code: str | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS undo_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    path TEXT NOT NULL,
    pre_image BLOB NOT NULL,
    pre_revision TEXT NOT NULL,
    post_revision TEXT NOT NULL,
    recorded_at INTEGER NOT NULL DEFAULT 0
)
"""


def open_journal(store_dir: Path) -> Journal:
    """Open/create ``<store_dir>/journal.db`` and its schema (idempotent)."""
    store_dir = Path(store_dir)
    store_dir.mkdir(parents=True, exist_ok=True)
    path = store_dir / "journal.db"
    conn = sqlite3.connect(path)
    conn.execute(_SCHEMA)
    conn.commit()
    return Journal(path=path, conn=conn)


def record(
    j: Journal,
    batch_id: str,
    path: str,
    pre_image: bytes,
    pre_revision: str,
    post_revision: str,
) -> None:
    """Append a batch's pre-image for ``path`` (write-ahead: call before write)."""
    j.conn.execute(
        "INSERT INTO undo_entries "
        "(batch_id, path, pre_image, pre_revision, post_revision) "
        "VALUES (?, ?, ?, ?, ?)",
        (batch_id, path, sqlite3.Binary(pre_image), pre_revision, post_revision),
    )
    j.conn.commit()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_write(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` via tmp file + fsync + os.replace.

    The original inode is never written, so hard links to the pre-image keep
    their bytes and readers never observe a partially written file.
    """
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def undo_last(j: Journal, repo, path: str) -> UndoResult:
    """Restore the most recent pre-image for ``path``, or refuse structured.

    Refuses with ``stale_revision`` when the current disk bytes no longer
    match the entry's post_revision (someone edited after the batch). The
    restored bytes are reindexed before returning.
    """
    row = j.conn.execute(
        "SELECT id, pre_image, pre_revision, post_revision "
        "FROM undo_entries WHERE path = ? ORDER BY id DESC LIMIT 1",
        (path,),
    ).fetchone()
    if row is None:
        return UndoResult(ok=False, revision=None, error_code="unknown_target")

    entry_id, pre_image, pre_revision, post_revision = row
    if isinstance(pre_image, str):
        pre_image = pre_image.encode("utf-8")
    target = repo.root / path
    if not target.is_file() or _sha(target.read_bytes()) != post_revision:
        return UndoResult(ok=False, revision=None, error_code="stale_revision")

    # Local import: write.py imports this module for journal writes; the
    # cycle is only closed at call time.
    from glyphon.indexer import index_repo

    atomic_write(target, pre_image)
    index_repo(repo.root, repo.graph)
    j.conn.execute("DELETE FROM undo_entries WHERE id = ?", (entry_id,))
    j.conn.commit()
    return UndoResult(ok=True, revision=pre_revision, error_code=None)


def peek_last(j: Journal, repo, path: str) -> UndoResult:
    """Read-only preview of ``undo_last`` (m2.md §3.4 undo apply=false).

    Applies the SAME gates (no history ⇒ unknown_target; changed-since ⇒
    stale_revision) but never writes, reindexes or pops: on success it returns
    the pre_revision that WOULD be restored. The preview is a promise — a
    successful peek is exactly what a following ``undo_last`` will restore.
    """
    row = j.conn.execute(
        "SELECT pre_revision, post_revision "
        "FROM undo_entries WHERE path = ? ORDER BY id DESC LIMIT 1",
        (path,),
    ).fetchone()
    if row is None:
        return UndoResult(ok=False, revision=None, error_code="unknown_target")
    pre_revision, post_revision = row
    target = repo.root / path
    if not target.is_file() or _sha(target.read_bytes()) != post_revision:
        return UndoResult(ok=False, revision=None, error_code="stale_revision")
    return UndoResult(ok=True, revision=pre_revision, error_code=None)
