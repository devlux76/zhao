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
    if node.type == "ERROR" or node.is_missing:
        out.append(
            {
                "start_byte": node.start_byte,
                "end_byte": node.end_byte,
                "type": node.type,
            }
        )
    for child in node.children:
        _collect_syntax_errors(child, out)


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


def _verify_pre_images(resolved: Sequence[_ResolvedPlan]) -> dict[str, Any] | None:
    for item in resolved:
        if item.plan.pre_image is None:
            if item.disk_path.exists():
                return error_envelope(
                    "already_exists",
                    f"{item.rel!r} already exists",
                    path=item.rel,
                )
            continue
        try:
            disk = item.disk_path.read_bytes()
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

    pre_err = _verify_pre_images(resolved)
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
        pre_err = _verify_pre_images(resolved)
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
        j = repo.open_journal()
        written: list[_ResolvedPlan] = []
        try:
            journal.record_batch(j, batch_id, entries, committed=False)
            try:
                for item in to_write:
                    journal.atomic_write(item.disk_path, item.plan.post_image, root=repo.root)
                    written.append(item)
            except OSError as write_exc:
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
                return error_envelope("write_failed", f"atomic write failed: {write_exc}")
            journal.commit_batch(j, batch_id)
        finally:
            journal.close_journal(j)

        indexer.index_paths(
            repo.root,
            repo.store,
            [item.rel for item in to_write],
            pack_registry=reg,
        )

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


__all__ = [
    "PlannedWrite",
    "bytes_changed",
    "commit_plan",
    "error_envelope",
    "unified_diff",
    "validate_bytes",
]
