"""Unified atomic multi-file transaction commit pipeline.

Shared by :mod:`zhao.tx` and :mod:`zhao.rename` under a strict downward DAG
(``checks`` -> ``tx_commit`` -> ``tx`` / ``rename``). Handles path containment,
unified diff + byte metrics, whole-file syntax validation, revision/existence
checks, optional container checks, 2-phase write-ahead journaling, rollback
(including ``rollback_failed`` preservation), and targeted reindexing.
"""

from __future__ import annotations

import difflib
import errno
import os
import stat
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zhao import checks, indexer, journal, paths, plugins
from zhao.nav import Repo
from zhao.plugins import PackRegistry


@dataclass(frozen=True)
class PlannedWrite:
    """One file's planned transition in a multi-file transaction."""

    path: str
    pre_image: bytes | None  # None iff creating a new file (undo unlinks)
    post_image: bytes
    expected_revision: str | None = None


@dataclass(frozen=True)
class _ResolvedPlan:
    rel: str
    disk_path: Path
    plan: PlannedWrite
    diff: str
    changed: int
    is_noop: bool


def error_envelope(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Return a structured refusal envelope."""
    return {
        "ok": False,
        "applied": False,
        "error": {"code": code, "message": message, **extra},
    }


def _collect_syntax_errors(node: Any, out: list[dict[str, Any]]) -> None:
    if node is None:
        return
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "ERROR" or current.is_missing:
            out.append(
                {
                    "start_byte": current.start_byte,
                    "end_byte": current.end_byte,
                    "type": current.type,
                }
            )
        stack.extend(reversed(current.children))


def validate_bytes(
    rel: str,
    data: bytes,
    *,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Validate ``data`` via the active pack for ``rel``; skip if unclaimed."""
    reg = plugins.registry() if pack_registry is None else pack_registry
    pack = plugins.pack_for_path(rel, reg)
    if pack is None:
        return {"ok": True, "skipped": True, "errors": []}
    tree = pack.parse(rel, data)
    errors: list[dict[str, Any]] = []
    _collect_syntax_errors(tree.root_node, errors)
    return {"ok": len(errors) == 0, "skipped": False, "errors": errors}


def _split_lf(data: bytes) -> list[str]:
    text = data.decode("utf-8")
    if not text:
        return []
    parts = text.split("\n")
    if parts[-1] == "":
        return [p + "\n" for p in parts[:-1]]
    return [p + "\n" for p in parts[:-1]] + [parts[-1]]


def unified_diff(path: str, old: bytes, new: bytes) -> str:
    """Unified diff splitting strictly on LF so CRLF/CR changes stay visible."""
    if old == new:
        return ""
    try:
        old.decode("utf-8")
        new.decode("utf-8")
    except UnicodeDecodeError:
        return f"Binary files a/{path} and b/{path} differ\n"
    raw = difflib.unified_diff(
        _split_lf(old),
        _split_lf(new),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
    )
    out: list[str] = []
    for line in raw:
        if line.endswith("\n"):
            out.append(line)
        else:
            out.append(line + "\n\\ No newline at end of file\n")
    return "".join(out)


def bytes_changed(old: bytes, new: bytes) -> int:
    """Minimal changed byte count between ``old`` and ``new``."""
    if old == new:
        return 0
    prefix = 0
    limit = min(len(old), len(new))
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    max_suffix = limit - prefix
    while suffix < max_suffix and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]:
        suffix += 1
    a = old[prefix : len(old) - suffix]
    b = new[prefix : len(new) - suffix]
    if len(a) + len(b) > 1_000_000:
        return max(len(a), len(b))
    a_lines = a.splitlines(keepends=True)
    b_lines = b.splitlines(keepends=True)
    total = 0
    if len(a_lines) + len(b_lines) > 20_000:
        return max(len(a), len(b))
    line_sm = difflib.SequenceMatcher(None, a_lines, b_lines)
    for tag, i1, i2, j1, j2 in line_sm.get_opcodes():
        if tag == "equal":
            continue
        ab = b"".join(a_lines[i1:i2])
        bb = b"".join(b_lines[j1:j2])
        if tag == "delete":
            total += len(ab)
        elif tag == "insert":
            total += len(bb)
        else:
            if len(ab) + len(bb) > 64_000:
                total += max(len(ab), len(bb))
                continue
            byte_sm = difflib.SequenceMatcher(None, ab, bb)
            for btag, bi1, bi2, bj1, bj2 in byte_sm.get_opcodes():
                if btag == "delete":
                    total += bi2 - bi1
                elif btag == "insert":
                    total += bj2 - bj1
                elif btag == "replace":
                    total += max(bi2 - bi1, bj2 - bj1)
    return total


def _open_parent(root: Path, rel: str, *, create: bool) -> tuple[int, str]:
    parts = Path(rel).parts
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
                os.mkdir(part, dir_fd=directory)
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
            os.close(directory)
            directory = child
        return directory, parts[-1]
    except BaseException:
        os.close(directory)
        raise


def _safe_exists(root: Path, rel: str) -> bool:
    directory, name = _open_parent(root, rel, create=False)
    try:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True
    finally:
        try:
            os.unlink(temp, dir_fd=directory)
        except FileNotFoundError:
            pass
        os.close(directory)


def _safe_read(root: Path, rel: str) -> bytes | None:
    directory, name = _open_parent(root, rel, create=False)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "transaction target is not a regular file", rel)
            with os.fdopen(fd, "rb") as source:
                fd = -1
                return source.read()
        finally:
            if fd >= 0:
                os.close(fd)
    finally:
        os.close(directory)


def _safe_write(
    root: Path, rel: str, data: bytes, *, expected_current: bytes | None
) -> None:
    directory, name = _open_parent(root, rel, create=True)
    temp = f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        mode = 0o666
        try:
            target = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(target.st_mode):
                raise OSError(errno.ELOOP, "transaction target is not a regular file", rel)
            mode = stat.S_IMODE(target.st_mode)
        fd = os.open(
            temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=directory
        )
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        except BaseException:
            try:
                os.unlink(temp, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
        if expected_current is None:
            os.link(
                temp, name, src_dir_fd=directory, dst_dir_fd=directory,
                follow_symlinks=False,
            )
            os.unlink(temp, dir_fd=directory)
        else:
            try:
                target_fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
            except FileNotFoundError as exc:
                raise OSError(errno.ESTALE, "transaction target disappeared", rel) from exc
            try:
                if not stat.S_ISREG(os.fstat(target_fd).st_mode):
                    raise OSError(errno.ELOOP, "transaction target is not a regular file", rel)
                with os.fdopen(target_fd, "rb") as current_file:
                    target_fd = -1
                    current = current_file.read()
            finally:
                if target_fd >= 0:
                    os.close(target_fd)
            if current != expected_current:
                raise OSError(errno.ESTALE, "transaction target changed before replacement", rel)
            os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)


def _safe_unlink(root: Path, rel: str) -> None:
    directory, name = _open_parent(root, rel, create=False)
    try:
        os.unlink(name, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)


def _verify_pre_images(
    root: Path, resolved: Sequence[_ResolvedPlan]
) -> dict[str, Any] | None:
    for item in resolved:
        try:
            if item.plan.pre_image is None:
                if _safe_exists(root, item.rel):
                    return error_envelope(
                        "already_exists",
                        f"{item.rel!r} already exists",
                        path=item.rel,
                    )
                continue
            disk = _safe_read(root, item.rel)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
                return error_envelope(
                    "outside_active_root",
                    f"{item.rel!r} no longer resolves through safe repository directories",
                    path=item.rel,
                )
            disk = None
        if disk is None:
            return error_envelope(
                "stale_revision",
                f"{item.rel!r} is missing or unreadable on disk",
                path=item.rel,
            )
        disk_sha = journal.sha256_bytes(disk)
        if disk != item.plan.pre_image or (
            item.plan.expected_revision is not None
            and disk_sha != item.plan.expected_revision
        ):
            return error_envelope(
                "stale_revision",
                f"{item.rel!r} changed on disk since it was read",
                path=item.rel,
                revision=disk_sha,
            )
    return None


def _pending_error(repo: Repo) -> dict[str, Any] | None:
    try:
        j = repo.open_journal()
    except Exception as exc:
        return error_envelope("journal_failed", f"cannot inspect undo journal: {exc}")
    try:
        pending = journal.pending_batches(j)
    finally:
        journal.close_journal(j)
    if pending:
        return error_envelope(
            "recovery_required",
            "an interrupted transaction must be recovered before further writes",
            batch_ids=pending,
        )
    return None


def _commit_plan_locked(
    repo: Repo,
    plans: Sequence[PlannedWrite],
    *,
    apply: bool = False,
    check: bool = False,
    pack_registry: PackRegistry | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, preview, or atomically commit a multi-file transaction plan."""
    if not plans:
        return error_envelope("empty_batch", "transaction plan is empty")
    reg = plugins.registry() if pack_registry is None else pack_registry

    resolved: list[_ResolvedPlan] = []
    seen_rels: set[str] = set()
    for plan in plans:
        try:
            rel, disk_path = paths.resolve_target(repo.root, plan.path)
        except paths.OutsideRepoError as exc:
            return error_envelope("outside_active_root", str(exc), path=plan.path)
        if rel in seen_rels:
            return error_envelope(
                "overlap_conflict",
                f"duplicate target path in transaction: {rel!r}",
                path=rel,
            )
        seen_rels.add(rel)
        old = b"" if plan.pre_image is None else plan.pre_image
        diff = unified_diff(rel, old, plan.post_image)
        changed = bytes_changed(old, plan.post_image)
        is_noop = plan.pre_image is not None and plan.post_image == plan.pre_image
        resolved.append(_ResolvedPlan(rel, disk_path, plan, diff, changed, is_noop))

    combined_diff = "".join(item.diff for item in resolved if item.diff)
    total_changed = sum(item.changed for item in resolved)
    affected = [
        {
            "path": item.rel,
            "bytes_changed": item.changed,
            "created": item.plan.pre_image is None,
        }
        for item in resolved
    ]

    flat_errors: list[dict[str, Any]] = []
    per_file_val: dict[str, dict[str, Any]] = {}
    all_valid = True
    for item in resolved:
        vres = validate_bytes(item.rel, item.plan.post_image, pack_registry=reg)
        per_file_val[item.rel] = vres
        if not vres["ok"]:
            all_valid = False
            for err in vres["errors"]:
                flat_errors.append({"path": item.rel, **err})
    validation = {"ok": all_valid, "errors": flat_errors, "files": per_file_val}
    if not all_valid:
        return {
            **error_envelope(
                "syntax_rejected",
                "proposed edit produced syntax errors",
                validation=validation,
            ),
            "validation": validation,
            "diff": combined_diff,
            "bytes_changed": total_changed,
        }

    extras = dict(extra) if extra else {}
    if not apply:
        return {
            "ok": True,
            "applied": False,
            "diff": combined_diff,
            "bytes_changed": total_changed,
            "validation": validation,
            "affected": affected,
            **extras,
        }

    pending = _pending_error(repo)
    if pending is not None:
        return pending
    if repo.store.needs_reindex:
        return error_envelope(
            "recovery_required", "repository index requires recovery before transactions"
        )

    if repo.store.needs_reindex:
        return error_envelope(
            "recovery_required", "repository index requires recovery before transactions"
        )
    pre_err = _verify_pre_images(repo.root, resolved)
    if pre_err is not None:
        return pre_err

    check_dict: dict[str, Any] | None = None
    if check:
        raw_check = checks.check_repo(
            repo.root,
            files=[item.rel for item in resolved],
            overlay={item.rel: item.plan.post_image for item in resolved},
            pack_registry=reg,
        )
        check_dict = (
            raw_check.as_dict()
            if isinstance(raw_check, checks.CheckResult)
            else dict(raw_check)
        )
        if not check_dict.get("ok"):
            return {
                **error_envelope(
                    "check_failed",
                    "container check failed",
                    check=check_dict,
                ),
                "check": check_dict,
                "diff": combined_diff,
                "bytes_changed": total_changed,
                "validation": validation,
            }

    with repo.store.lock:
        pre_err = _verify_pre_images(repo.root, resolved)
        if pre_err is not None:
            return pre_err

        to_write = [item for item in resolved if not item.is_noop]
        new_revisions = {
            item.rel: journal.sha256_bytes(item.plan.post_image) for item in resolved
        }

        if not to_write:
            payload: dict[str, Any] = {
                "ok": True,
                "applied": True,
                "batch_id": None,
                "new_revisions": new_revisions,
                "paths": [item.rel for item in resolved],
                "diff": "",
                "bytes_changed": 0,
                "validation": validation,
                "affected": affected,
                **extras,
            }
            if len(resolved) == 1:
                payload["new_revision"] = new_revisions[resolved[0].rel]
                payload["path"] = str(resolved[0].disk_path)
            if check_dict is not None:
                payload["check"] = check_dict
            return payload

        batch_id = uuid.uuid4().hex
        entries = [
            journal.JournalEntry(
                path=item.rel,
                post_sha256=new_revisions[item.rel],
                pre_image=item.plan.pre_image,
                pre_sha256=(
                    None
                    if item.plan.pre_image is None
                    else journal.sha256_bytes(item.plan.pre_image)
                ),
            )
            for item in to_write
        ]
        try:
            j = repo.open_journal()
        except Exception as exc:
            return error_envelope("journal_failed", f"cannot open undo journal: {exc}")
        written: list[_ResolvedPlan] = []
        write_error: dict[str, Any] | None = None
        journal_error: Exception | None = None
        try:
            try:
                journal.record_batch(
                    j, batch_id, entries, committed=False, check_metadata=check_dict
                )
            except Exception as exc:
                return error_envelope(
                    "journal_failed", f"cannot record undo batch: {exc}", batch_id=batch_id
                )
            for item in to_write:
                write_error = _verify_pre_images(repo.root, [item])
                if write_error is not None:
                    break
                try:
                    _safe_write(
                        repo.root, item.rel, item.plan.post_image,
                        expected_current=item.plan.pre_image,
                    )
                    written.append(item)
                except OSError as write_exc:
                    write_error = (
                        _verify_pre_images(repo.root, [item])
                        if write_exc.errno == errno.ESTALE
                        else None
                    ) or error_envelope(
                        "write_failed", f"atomic write failed: {write_exc}", path=item.rel
                    )
                    break
            if write_error is not None:
                rollback_errors: list[str] = []
                for item in reversed(written):
                    try:
                        if item.plan.pre_image is None:
                            _safe_unlink(repo.root, item.rel)
                        else:
                            _safe_write(
                                repo.root, item.rel, item.plan.pre_image,
                                expected_current=item.plan.post_image,
                            )
                    except OSError as rb_exc:
                        rollback_errors.append(f"{item.rel}: {rb_exc}")
                if rollback_errors:
                    return error_envelope(
                        "rollback_failed",
                        f"write failed ({write_exc}) and rollback failed",
                        failed_paths=rollback_errors,
                        batch_id=batch_id,
                    )
                journal.delete_batch(j, batch_id)
                return {**write_error, "error": {**write_error["error"], "batch_id": batch_id}}
            try:
                if not journal.commit_batch(j, batch_id):
                    raise RuntimeError("write-ahead batch disappeared before commit")
            except Exception as exc:
                journal_error = exc
        finally:
            journal.close_journal(j)

        index_error: Exception | None = None
        try:
            indexer.index_paths(
                repo.root,
                repo.store,
                [item.rel for item in to_write],
                pack_registry=reg,
            )
        except Exception as exc:
            index_error = exc
            try:
                indexer.index_repo(repo.root, repo.store, pack_registry=reg)
                repo.store.needs_reindex = False
            except Exception:
                repo.store.needs_reindex = True

    payload = {
        "ok": True,
        "applied": True,
        "batch_id": batch_id,
        "new_revisions": new_revisions,
        "paths": [item.rel for item in resolved],
        "diff": combined_diff,
        "bytes_changed": total_changed,
        "validation": validation,
        "affected": affected,
        **extras,
    }
    if len(resolved) == 1:
        payload["new_revision"] = new_revisions[resolved[0].rel]
        payload["path"] = str(resolved[0].disk_path)
    if check_dict is not None:
        payload["check"] = check_dict
    if journal_error is not None:
        return {
            **error_envelope(
                "journal_commit_failed",
                f"files were applied but the undo batch could not be committed: {journal_error}",
                batch_id=batch_id,
                applied=True,
                needs_recovery=True,
            ),
            "batch_id": batch_id,
            "applied": True,
            "paths": payload["paths"],
            "index_repaired": index_error is None,
        }
    if index_error is not None and repo.store.needs_reindex:
        return {
            **error_envelope(
                "reindex_failed",
                f"files were applied but the repository index could not be repaired: {index_error}",
                batch_id=batch_id,
                applied=True,
                needs_reindex=True,
            ),
            "batch_id": batch_id,
            "applied": True,
            "paths": payload["paths"],
            "check": check_dict,
        }
    if index_error is not None:
        payload["index_rebuilt"] = True
    return payload


def commit_plan(
    repo: Repo,
    plans: Sequence[PlannedWrite],
    *,
    apply: bool = False,
    check: bool = False,
    pack_registry: PackRegistry | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, preview, or atomically commit a multi-file transaction plan."""
    with repo.store.lock:
        return _commit_plan_locked(
            repo, plans, apply=apply, check=check, pack_registry=pack_registry, extra=extra
        )


__all__ = [
    "PlannedWrite",
    "bytes_changed",
    "commit_plan",
    "error_envelope",
    "unified_diff",
    "validate_bytes",
]
