"""create_file: write a NEW file through the same journal as every other edit.

Preview first (``apply=false``): refuses a path that already exists, lies
under ``.git/``, is git-ignored, is larger than 2 MB, or (for a file a
language pack owns) does not parse. Apply re-checks that the path is still
free, journals an ABSENT pre-image, then creates the file EXCLUSIVELY (tmp
file + ``os.link``, which never replaces an existing entry) and reindexes.

Undo deletes the file again (journal.ABSENT pre-image). Parent directories
created for it stay behind; they are empty and untracked by git.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

from zhao import container_check
from zhao.indexer import index_repo
from zhao.journal import ABSENT, mark_committed, open_repo_journal, record
from zhao.packs import pack_for_path
from zhao.read import Repo
from zhao.write import (
    ApplyResult,
    SpliceResult,
    Validation,
    _apply_failure,
    _bytes_changed,
    _refusal,
    _sha,
    _store_file,
    _unified_diff,
    syntax_detail,
    validate,
)

_MAX_BYTES = 2_000_000


def _occupied(target: Path) -> bool:
    """True when ``target`` (or a symlink there) exists, or a parent is a file."""
    if os.path.lexists(target):
        return True
    return any(p.exists() and not p.is_dir() for p in target.parents)


def preview_create_file(repo: Repo, path: str, content: str) -> SpliceResult:
    """Preview creating ``path`` with ``content``; never mutates anything."""
    if path in ("", "."):
        return _refusal(b"", "invalid_path", detail="create_file needs a file path, not the repo root")
    if path.split("/", 1)[0] == ".git":
        return _refusal(b"", "unindexed_file", detail="files under .git/ are never edited")
    target = repo.root / path
    if _occupied(target):
        return _refusal(b"", "collision", detail=(
            f"{path} already exists (or a parent is a file): edit it with "
            "text_edit / replace_body / insert_adjacent instead"))
    data = content.encode("utf-8")
    if len(data) > _MAX_BYTES:
        return _refusal(b"", "invalid_path", detail=f"{path} content is larger than 2 MB")
    ignored = subprocess.run(["git", "-C", str(repo.root), "check-ignore", "-q", "--", path],
                             capture_output=True).returncode == 0
    if ignored:
        return _refusal(b"", "unindexed_file", detail=f"{path} is git-ignored; Zhao never writes ignored files")
    validation = validate(data, path, root=repo.root) if pack_for_path(path) is not None else Validation(True, [])
    return SpliceResult(
        ok=validation.ok,
        new_source=data,
        validation=validation,
        error_code=None if validation.ok else validation.error_code or "syntax_rejected",
        candidates=[],
        diff=_unified_diff(path, b"", data),
        bytes_changed=_bytes_changed(b"", data),
        source_revision=ABSENT,
        detail=None if validation.ok else syntax_detail(path, data, validation),
    )


def _create_exclusive(target: Path, data: bytes) -> bool:
    """Write ``data`` to a NEW ``target``: tmp + fsync + link. False if taken.

    ``os.link`` fails with FileExistsError instead of replacing, so a file
    that appeared since the preview is never clobbered. The tmp file is
    opened with 0o666 so the process umask decides the final mode."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def apply_create_file(repo: Repo, path: str, content: str, *, check: bool = False) -> ApplyResult:
    """Create ``path``: preview gates, journal (ABSENT pre-image), exclusive write, reindex."""
    preview = preview_create_file(repo, path, content)
    if not preview.ok:
        return _apply_failure(preview)
    contents = {path: preview.new_source}
    checked = container_check.check_repo(repo.root, contents, contents) if check else None
    if checked is not None and not checked.ok:
        return _apply_failure(preview, "check_failed", checked)
    target = repo.root / path
    if _occupied(target):
        return _apply_failure(preview, "collision", checked)
    batch_id = uuid.uuid4().hex
    j = open_repo_journal(_store_file(repo))
    try:
        record(j, batch_id, path, b"", ABSENT, _sha(preview.new_source),
               check_digests=checked.digests if checked else None)
        if not _create_exclusive(target, preview.new_source):
            j.conn.execute("DELETE FROM undo_entries WHERE batch_id = ?", (batch_id,))
            j.conn.commit()
            return _apply_failure(preview, "collision", checked)
        mark_committed(j, batch_id)
        index_repo(repo.root, repo.graph)
    finally:
        j.conn.close()
    return ApplyResult(
        applied=True,
        new_revision=_sha(preview.new_source),
        batch_id=batch_id,
        validation=preview.validation,
        diff=preview.diff,
        bytes_changed=preview.bytes_changed,
        check=checked,
    )
