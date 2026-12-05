"""Unified atomic multi-file transaction commit pipeline.

Shared by :mod:`zhao.tx` and :mod:`zhao.rename` under a strict downward DAG
(``checks`` -> ``tx_commit`` -> ``tx`` / ``rename``). Handles path containment,
unified diff + byte metrics, whole-file syntax validation, revision/existence
checks, optional container checks, 2-phase write-ahead journaling, rollback
(including ``rollback_failed`` preservation), and targeted reindexing.
"""

from __future__ import annotations

import difflib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zhao import checks, committer, fsio, indexer, journal, limits, paths, plugins, store
from zhao.nav import Repo
from zhao.plugins import PackRegistry

# Combined changed bytes beyond which diffing falls back to a bounded summary.
DIFF_WORK_LIMIT = 2_000_000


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
        if current is None:
            continue
        if current.type == "ERROR" or current.is_missing:
            out.append(
                {
                    "start_byte": current.start_byte,
                    "end_byte": current.end_byte,
                    "type": current.type,
                }
            )
        # Push right-to-left so children pop in document order.
        for child in reversed(list(current.children)):
            stack.append(child)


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
    text = data.decode("utf-8", "replace")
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
    if len(old) + len(new) > DIFF_WORK_LIMIT:
        return (
            f"Binary files a/{path} and b/{path} differ "
            f"({len(old)} -> {len(new)} bytes)"
        )
    try:
        old.decode("utf-8")
        new.decode("utf-8")
    except UnicodeDecodeError:
        return (
            f"Binary files a/{path} and b/{path} differ "
            f"({len(old)} -> {len(new)} bytes)"
        )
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
    if len(a) + len(b) > DIFF_WORK_LIMIT:
        # Upper-bound estimate: skip the quadratic matching work entirely.
        return max(len(a), len(b))
    a_lines = a.splitlines(keepends=True)
    b_lines = b.splitlines(keepends=True)
    total = 0
    line_sm = difflib.SequenceMatcher(None, a_lines, b_lines, autojunk=False)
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
            byte_sm = difflib.SequenceMatcher(None, ab, bb, autojunk=False)
            for btag, bi1, bi2, bj1, bj2 in byte_sm.get_opcodes():
                if btag == "delete":
                    total += bi2 - bi1
                elif btag == "insert":
                    total += bj2 - bj1
                elif btag == "replace":
                    total += max(bi2 - bi1, bj2 - bj1)
    return total


class _StaleTarget(Exception):
    """Internal signal: a target changed after the batch-level pre-image check."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        super().__init__(rel)


def _verify_write_target(item: _ResolvedPlan, root: Path) -> None:
    """Re-read the target immediately before its write (per-write CAS)."""
    if item.plan.pre_image is None:
        try:
            fsio.contained_read(root, item.rel)
        except FileNotFoundError:
            return
        except paths.OutsideRepoError:
            raise
        except OSError as exc:
            raise _StaleTarget(item.rel) from exc
        raise _StaleTarget(item.rel)
    try:
        disk = fsio.contained_read(root, item.rel)
    except paths.OutsideRepoError:
        raise
    except OSError as exc:
        raise _StaleTarget(item.rel) from exc
    if disk != item.plan.pre_image:
        raise _StaleTarget(item.rel)


def _verify_pre_images(
    resolved: Sequence[_ResolvedPlan], root: Path
) -> dict[str, Any] | None:
    for item in resolved:
        if item.plan.pre_image is None:
            try:
                fsio.contained_read(root, item.rel)
            except FileNotFoundError:
                continue
            except paths.OutsideRepoError as exc:
                return error_envelope(
                    "outside_active_root", str(exc), path=item.rel
                )
            except OSError:
                pass
            return error_envelope(
                "already_exists",
                f"{item.rel!r} already exists",
                path=item.rel,
            )
        try:
            disk = fsio.contained_read(root, item.rel)
        except paths.OutsideRepoError as exc:
            return error_envelope("outside_active_root", str(exc), path=item.rel)
        except OSError:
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


@dataclass
class PreparedCommit:
    """Everything :func:`execute_commit` needs after :func:`prepare_commit` passed."""

    resolved: list[_ResolvedPlan]
    combined_diff: str
    total_changed: int
    affected: list[dict[str, Any]]
    validation: dict[str, Any]
    check_dict: dict[str, Any] | None
    extras: dict[str, Any]
    reg: PackRegistry
    base_gen: int | None = None
    read_paths: frozenset[str] = frozenset()
    read_names: frozenset[str] = frozenset()


def prepare_commit(
    repo: Repo,
    plans: Sequence[PlannedWrite],
    *,
    check: bool = False,
    pack_registry: PackRegistry | None = None,
    extra: Mapping[str, Any] | None = None,
    base_gen: int | None = None,
    read_paths: Sequence[str] = (),
    read_names: Sequence[str] = (),
) -> tuple[PreparedCommit | None, dict[str, Any] | None]:
    """Resolve, validate and container-check a plan without holding the store lock.

    Returns ``(prepared, None)`` when the plan may proceed, or ``(None, envelope)``
    for a refusal. Pass ``prepared`` to :func:`execute_commit` under the lock.
    """
    if not plans:
        return None, error_envelope("empty_batch", "transaction plan is empty")
    reg = plugins.registry() if pack_registry is None else pack_registry

    resolved: list[_ResolvedPlan] = []
    seen_rels: set[str] = set()
    for plan in plans:
        try:
            rel, disk_path = paths.resolve_target(repo.root, plan.path)
        except paths.OutsideRepoError as exc:
            return None, error_envelope("outside_active_root", str(exc), path=plan.path)
        if rel in seen_rels:
            return None, error_envelope(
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
        return None, {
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
    pre_err = _verify_pre_images(resolved, repo.root)
    if pre_err is not None:
        return None, pre_err

    check_dict: dict[str, Any] | None = None
    if check:
        with limits.checks():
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
            return None, {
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

    return (
        PreparedCommit(
            resolved=resolved,
            combined_diff=combined_diff,
            total_changed=total_changed,
            affected=affected,
            validation=validation,
            check_dict=check_dict,
            extras=extras,
            reg=reg,
            base_gen=base_gen,
            read_paths=frozenset(read_paths),
            read_names=frozenset(read_names),
        ),
        None,
    )


def execute_commit(repo: Repo, prepared: PreparedCommit, *, apply: bool) -> dict[str, Any]:
    """Re-verify pre-images, then preview or atomically apply a prepared plan.

    The caller holds the committer section (the store's writer lock). The section serializes validate-then-apply and records each
    applied commit; this function takes it again, which is an RLock re-entry.
    """
    c = committer.committer_for(repo.store)
    with c.section():
        return _execute_commit_locked(repo, prepared, apply=apply, c=c)


def _execute_commit_locked(
    repo: Repo, prepared: PreparedCommit, *, apply: bool, c: committer.Committer
) -> dict[str, Any]:
    """Body of :func:`execute_commit`; the committer section is held."""
    resolved = prepared.resolved
    combined_diff = prepared.combined_diff
    total_changed = prepared.total_changed
    affected = prepared.affected
    validation = prepared.validation
    check_dict = prepared.check_dict
    extras = prepared.extras
    reg = prepared.reg

    pre_err = _verify_pre_images(resolved, repo.root)
    if pre_err is not None:
        return pre_err

    conflict = c.conflicts(prepared.base_gen, prepared.read_paths, prepared.read_names)
    if conflict is not None:
        return error_envelope(
            "stale_revision",
            "something this edit depended on changed since it was planned",
            **conflict,
        )

    if not apply:
        payload: dict[str, Any] = {
            "ok": True,
            "applied": False,
            "diff": combined_diff,
            "bytes_changed": total_changed,
            "validation": validation,
            "affected": affected,
            **extras,
        }
        if check_dict is not None:
            payload["check"] = check_dict
        return payload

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
    j = repo.open_journal()
    pending = journal.pending_rows_for_paths(j, [item.rel for item in to_write])
    if pending:
        journal.close_journal(j)
        return error_envelope(
            "recovery_required",
            "unresolved pending journal batch blocks writes to these paths",
            batch_id=pending[0]["batch_id"],
            paths=sorted({row["path"] for row in pending}),
        )
    written_rels = [item.rel for item in to_write]
    before = committer.names_for(repo.store, written_rels)
    written: list[_ResolvedPlan] = []
    try:
        journal.record_batch(j, batch_id, entries, committed=False, check=check_dict)
        try:
            for item in to_write:
                if item.plan.pre_image is not None:
                    store.retain_version(repo.store, item.plan.pre_image)
            for item in to_write:
                _verify_write_target(item, repo.root)
                journal.atomic_write(item.disk_path, item.plan.post_image, root=repo.root)
                written.append(item)
        except (_StaleTarget, OSError) as write_exc:
            rollback_errors: list[str] = []
            for item in reversed(written):
                try:
                    if item.plan.pre_image is None:
                        journal.atomic_remove(
                            item.disk_path, root=repo.root, missing_ok=True
                        )
                    else:
                        journal.atomic_write(
                            item.disk_path, item.plan.pre_image, root=repo.root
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
            if isinstance(write_exc, paths.OutsideRepoError):
                return error_envelope(
                    "outside_active_root",
                    str(write_exc),
                    path=to_write[len(written)].rel,
                )
            if isinstance(write_exc, _StaleTarget):
                return error_envelope(
                    "stale_revision",
                    f"{write_exc.rel!r} changed on disk mid-batch",
                    path=write_exc.rel,
                )
            return error_envelope("write_failed", f"atomic write failed: {write_exc}")
        try:
            journal.commit_batch(j, batch_id)
        except Exception as exc:
            return {
                **error_envelope(
                    "journal_commit_failed",
                    f"journal commit failed after files landed: {exc}",
                    batch_id=batch_id,
                    paths=[item.rel for item in to_write],
                ),
                "applied": True,
                "batch_id": batch_id,
            }
    finally:
        journal.close_journal(j)

    try:
        indexer.index_paths(
            repo.root,
            repo.store,
            [item.rel for item in to_write],
            pack_registry=reg,
        )
    except Exception as exc:
        # The bytes landed even though the graph did not catch up: publish a new generation
        # and record the commit (with the pre-write names) so plans made earlier still see
        # that these paths changed.
        store.publish_snapshot(repo.store)
        c.record(
            committer.CommitRecord(
                repo.store._gen, batch_id, frozenset(written_rels), before
            )
        )
        return {
            **error_envelope(
                "reindex_failed",
                f"reindex failed after files landed: {exc}",
                batch_id=batch_id,
                paths=[item.rel for item in to_write],
            ),
            "applied": True,
            "batch_id": batch_id,
        }

    after = committer.names_for(repo.store, written_rels)
    c.record(
        committer.CommitRecord(
            repo.store._gen, batch_id, frozenset(written_rels), before | after
        )
    )
    # The graph caught up; let the background worker refresh changed vectors.
    if repo.embed is not None:
        repo.embed.poke()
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
    return payload


def commit_plan(
    repo: Repo,
    plans: Sequence[PlannedWrite],
    *,
    apply: bool = False,
    check: bool = False,
    pack_registry: PackRegistry | None = None,
    extra: Mapping[str, Any] | None = None,
    base_gen: int | None = None,
    read_paths: Sequence[str] = (),
    read_names: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate, preview, or atomically commit a multi-file transaction plan."""
    prepared, refusal = prepare_commit(
        repo,
        plans,
        check=check,
        pack_registry=pack_registry,
        extra=extra,
        base_gen=base_gen,
        read_paths=read_paths,
        read_names=read_names,
    )
    if prepared is None:
        assert refusal is not None
        return refusal
    if not apply:
        # A preview writes nothing, so it does not take the committer section.
        return _execute_commit_locked(repo, prepared, apply=False, c=committer.committer_for(repo.store))
    with committer.committer_for(repo.store).section():
        return execute_commit(repo, prepared, apply=apply)


__all__ = [
    "PlannedWrite",
    "PreparedCommit",
    "bytes_changed",
    "commit_plan",
    "error_envelope",
    "execute_commit",
    "prepare_commit",
    "unified_diff",
    "validate_bytes",
]
