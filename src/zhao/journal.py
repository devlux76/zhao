"""SQLite undo journal (m2.md §3.2): one pre-image stack per file.

The journal is a plain sqlite3 database. Since m3.md §3.5 (bug c6d7f84) each
repo owns a PER-REPO journal at ``<state>/repos/<hash16>.journal/journal.db``
— a sibling SUBDIR of its Ladybug store FILE ``<state>/repos/<hash16>`` — so
two repos in one state dir never collide. ``open_repo_journal`` QUARANTINES a
pre-existing shared ``<state>/repos/journal.db`` once (bug aade73d, issue #7):
the legacy file is preserved verbatim as ``journal.db.quarantine`` and NEVER
auto-assigned to a repo, then the per-repo path is authoritative. Connections
are closed after each apply/undo (hygiene: still-open <= 1 after N applies). It
never opens a second Ladybug handle (two handles on one store corrupt it).

Undo is a validated transaction: a batch may only be undone while the file is
still at its recorded post-image revision. Successful undo pops that entry so
repeated undo walks the per-file stack backwards. Atomic writes are shared
with the write API so both paths replace the directory entry (tmp + rename),
never modify the original inode in place.

m3.md §3.6: ``recover(repo)`` explicitly reconciles interrupted writes (no new
Ladybug handle — it reads through the repo's existing graph). ``atomic_write``
preserves the target's mode bits on both edit and undo; ownership, ACLs and
xattrs are NOT preserved (tmp+replace), hard links are intentionally broken by
the inode swap (the M2 atomicity guarantee), and symlinks are replaced as
regular files.
"""

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Journal:
    """Open journal handle: sqlite3 connection plus its on-disk location."""

    path: Path
    conn: sqlite3.Connection


# pre_revision of a file that did not exist before its batch (create_file):
# undo deletes it, and recover() drops the row if the create never landed.
ABSENT = "absent"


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
    recorded_at INTEGER NOT NULL DEFAULT 0,
    check_digests TEXT,
    committed INTEGER NOT NULL DEFAULT 1
)
"""
_KEEP_BATCHES = 1000  # undo history bound (#193)


def _open(path: Path) -> Journal:
    conn = sqlite3.connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_SCHEMA)
        columns = {column[1] for column in conn.execute("PRAGMA table_info(undo_entries)")}
        if "check_digests" not in columns:
            conn.execute("ALTER TABLE undo_entries ADD COLUMN check_digests TEXT")
        if "committed" not in columns:  # legacy rows: treated as landed (never dropped)
            conn.execute("ALTER TABLE undo_entries ADD COLUMN committed INTEGER NOT NULL DEFAULT 1")
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return Journal(path=path, conn=conn)


def open_journal(store_dir: Path) -> Journal:
    """Open/create ``<store_dir>/journal.db`` and its schema (idempotent).

    This is the LEGACY shared location (one journal.db for every repo under a
    state dir). Production paths use ``open_repo_journal`` (per-repo, bug
    c6d7f84); this stays for reading/migrating pre-existing shared journals.
    """
    store_dir = Path(store_dir)
    store_dir.mkdir(parents=True, exist_ok=True)
    return _open(store_dir / "journal.db")


def repo_journal_path(store_file: Path) -> Path:
    """Per-repo journal location (m3.md §3.5, bug c6d7f84).

    The Ladybug store is a FILE at ``<state>/repos/<hash16>`` (a same-name
    subdir is impossible), so the journal lives in the sibling SUBDIR
    ``<state>/repos/<hash16>.journal/journal.db``. Distinct repos hash to
    distinct leaves, so two repos in ONE state dir never share a journal.
    The file keeps the name ``journal.db`` (layout-agnostic observers glob it).
    """
    store_file = Path(store_file)
    return store_file.with_name(store_file.name + ".journal") / "journal.db"


def _quarantine_path(shared_dir: Path) -> Path:
    """Non-clobbering quarantine destination for the legacy shared journal.

    Normally ``journal.db.quarantine``; if that already exists (a prior legacy
    file was re-created and re-consumed) a ``.N`` suffix keeps every artifact,
    so quarantine never overwrites earlier preserved data.
    """
    base = shared_dir / "journal.db.quarantine"
    if not base.exists():
        return base
    n = 1
    while (shared_dir / f"journal.db.quarantine.{n}").exists():
        n += 1
    return shared_dir / f"journal.db.quarantine.{n}"


def _migrate_shared_journal(shared_dir: Path) -> None:
    """QUARANTINE a pre-existing shared ``journal.db`` (bug aade73d, issue #7).

    Legacy shared entries carry NO repo attribution, so ownership cannot be
    established. Auto-assigning them to the first activating repo is UNSAFE:
    when two repos (clones/worktrees) hold identical post-edit bytes at the
    same relative path, a FOREIGN entry's post_revision passes undo's
    stale-revision gate and restores the FOREIGN pre_image — wrong-repo
    corruption. Instead the whole shared journal is preserved verbatim as a
    quarantine artifact and NEVER merged into any per-repo journal; per-repo
    journals start clean and undo of a legacy entry returns ``unknown_target``.

    No data loss: the shared file is RENAMED (not deleted) to
    ``journal.db.quarantine`` — a complete sqlite DB with the legacy
    ``undo_entries`` table. The rename consumes ``journal.db`` so it is never
    replayed. A missing shared file is a no-op.

    Manual recovery path: open ``<state>/repos/journal.db.quarantine``
    read-only, inspect ``undo_entries`` (batch_id, path, pre_image,
    pre_revision, post_revision), verify which repo a row belongs to, and
    restore that pre_image by hand. Quarantine rows are deliberately NOT
    auto-undoable.
    """
    shared = Path(shared_dir) / "journal.db"
    if not shared.is_file():
        return
    shared.rename(_quarantine_path(shared.parent))


def open_repo_journal(store_file: Path) -> Journal:
    """Open/create the PER-REPO journal for a Ladybug store FILE (idempotent).

    Quarantines a legacy shared journal once if present
    (``_migrate_shared_journal``, bug aade73d) — legacy entries are preserved
    but NOT auto-assigned — then opens ``<store_file>.journal/journal.db``.
    Callers close the connection when done (close-after-apply hygiene:
    still-open <= 1 after N applies, m3.md §3.5).
    """
    store_file = Path(store_file)
    path = repo_journal_path(store_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    _migrate_shared_journal(store_file.parent)
    return _open(path)


def record(
    j: Journal,
    batch_id: str,
    path: str,
    pre_image: bytes,
    pre_revision: str,
    post_revision: str,
    *,
    check_digests: dict[str, str] | None = None,
) -> None:
    """Append a batch's pre-image for ``path`` (write-ahead: call before write)."""
    j.conn.execute(
        "INSERT INTO undo_entries "
        "(batch_id, path, pre_image, pre_revision, post_revision, check_digests, committed) "
        "VALUES (?, ?, ?, ?, ?, ?, 0)",
        (batch_id, path, sqlite3.Binary(pre_image), pre_revision, post_revision,
         json.dumps(check_digests, sort_keys=True) if check_digests is not None else None),
    )
    j.conn.commit()


def mark_committed(j: Journal, batch_id: str) -> None:
    """The batch's writes LANDED: recover() must never drop its rows again, even
    when a later ``git checkout`` puts a file back at its pre-image (#166).
    Also bounds the journal (#193): only the newest _KEEP_BATCHES batches keep
    their pre-images; older batches can no longer be undone."""
    j.conn.execute("UPDATE undo_entries SET committed = 1 WHERE batch_id = ?", (batch_id,))
    j.conn.execute(
        "DELETE FROM undo_entries WHERE batch_id IN (SELECT batch_id FROM undo_entries "
        "GROUP BY batch_id ORDER BY MAX(id) DESC LIMIT -1 OFFSET ?)",
        (_KEEP_BATCHES,),
    )
    j.conn.commit()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_image(target: Path) -> bytes | None:
    try:
        return target.read_bytes()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None


def atomic_write(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` via tmp file + fsync + os.replace.

    The original inode is never written, so hard links to the pre-image keep
    their bytes and readers never observe a partially written file. The
    target's mode bits are copied onto the tmp file before replacement (both
    edit and undo go through this function); a NEW file keeps mkstemp's 0600.

    Metadata policy (m3.md §3.6): mode preserved; ownership/ACLs/xattrs are
    NOT preserved (tmp+replace semantics); hard links are intentionally broken
    by the inode swap; symlinks are replaced as regular files.
    """
    path = Path(path)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None  # new file: keep mkstemp's default mode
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
    from zhao.indexer import index_repo

    if pre_revision == ABSENT:
        os.unlink(target)  # undo of create_file: the file did not exist
    else:
        atomic_write(target, pre_image)
    index_repo(repo.root, repo.graph)
    j.conn.execute("DELETE FROM undo_entries WHERE id = ?", (entry_id,))
    j.conn.commit()
    return UndoResult(ok=True, revision=pre_revision, error_code=None)


def undo_batch(j: Journal, repo, batch_id: str) -> UndoResult:
    """Restore every file of a rename batch, all-or-nothing (m3.md §3.3).

    Check every post-image before writing and again immediately before each
    restore. On failure, roll back completed restores and keep the journal.
    On success, reindex once and remove the entries.
    """
    rows = j.conn.execute(
        "SELECT id, path, pre_image, post_revision, pre_revision "
        "FROM undo_entries WHERE batch_id = ? ORDER BY id",
        (batch_id,),
    ).fetchall()
    if not rows:
        return UndoResult(ok=False, revision=None, error_code="unknown_target")

    # pre_image None = the file did not exist (ABSENT): restoring deletes it.
    restores: list[tuple[Path, bytes | None, bytes]] = []
    written: list[tuple[Path, bytes | None, bytes]] = []
    error_code = None
    try:
        for _id, path, pre_image, post_rev, pre_rev in rows:
            target = repo.root / path
            post_image = _read_image(target)
            if post_image is None or _sha(post_image) != post_rev:
                return UndoResult(ok=False, error_code="stale_revision")
            if isinstance(pre_image, str):
                pre_image = pre_image.encode("utf-8")
            restores.append((target, None if pre_rev == ABSENT else pre_image, post_image))

        for target, pre_image, post_image in reversed(restores):
            if _read_image(target) != post_image:
                error_code = "stale_revision"
                break
            if pre_image is None:
                os.unlink(target)
            else:
                atomic_write(target, pre_image)
            written.append((target, pre_image, post_image))
    except OSError:
        error_code = "write_failed"

    if error_code is not None:
        for target, restored, post_image in reversed(written):
            try:
                if _read_image(target) == restored:
                    atomic_write(target, post_image)
            except OSError:
                error_code = "rollback_failed"
        return UndoResult(ok=False, error_code=error_code)

    # Local import: write.py imports this module for journal writes; the cycle
    # is only closed at call time. ONE reindex for the whole restored batch.
    from zhao.indexer import index_repo

    index_repo(repo.root, repo.graph)
    j.conn.executemany(
        "DELETE FROM undo_entries WHERE id = ?", [(row[0],) for row in rows]
    )
    j.conn.commit()
    return UndoResult(ok=True, revision=None, error_code=None)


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


def recover(repo) -> None:
    """Reconcile interrupted writes with the undo journal (m3.md §3.6).

    Explicit and idempotent; uses the repo's EXISTING graph handle, never a
    second Ladybug handle on the store. For each entry:

    * disk == pre_revision — the write never landed: DELETE the unmatched row
      (the surviving bytes are already the entry's pre-image);
    * disk == post_revision — the write landed: KEEP the undo row and reindex
      once if the graph is stale (a failed reindex leaves it stale, never
      silently current);
    * disk == neither (including a missing file) — an external edit owns the
      file: KEEP the row so undo's stale gate refuses it.

    A clean repo is a no-op; repeated calls observe their own earlier work.
    Reindex exceptions propagate (the graph stays honestly stale).
    """
    store_file = Path(repo.graph.db.database_path)
    db_path = repo_journal_path(store_file)
    shared = store_file.parent / "journal.db"
    if not db_path.is_file() and not shared.is_file():
        return  # no journal at all: nothing to reconcile, no files created
    j = open_repo_journal(store_file)  # quarantines a legacy shared journal once
    try:
        rows = j.conn.execute(
            "SELECT id, path, pre_revision, post_revision, committed FROM undo_entries"
        ).fetchall()
        drop_ids: list[int] = []
        landed_ids: list[int] = []
        post_paths: set[str] = set()
        for entry_id, path, pre_revision, post_revision, committed in rows:
            target = repo.root / path
            if not target.is_file():
                if pre_revision == ABSENT and not committed:
                    drop_ids.append(entry_id)  # create_file never landed
                continue  # external deletion: keep the entry
            disk = _sha(target.read_bytes())
            if disk == pre_revision and not committed:
                drop_ids.append(entry_id)  # interrupted before the write landed
            elif disk == post_revision:
                post_paths.add(path)
                if not committed:
                    landed_ids.append(entry_id)  # landed, crashed before mark_committed
        if drop_ids:
            j.conn.executemany(
                "DELETE FROM undo_entries WHERE id = ?",
                [(entry_id,) for entry_id in drop_ids],
            )
            j.conn.commit()
        if landed_ids:
            j.conn.executemany(
                "UPDATE undo_entries SET committed = 1 WHERE id = ?",
                [(entry_id,) for entry_id in landed_ids],
            )
            j.conn.commit()
        if post_paths:
            # Local import: write.py imports this module for journal writes;
            # the cycle is only closed at call time.
            from zhao.indexer import index_repo, stale_files

            if post_paths.intersection(stale_files(repo.root, repo.graph)):
                index_repo(repo.root, repo.graph)
    finally:
        j.conn.close()
