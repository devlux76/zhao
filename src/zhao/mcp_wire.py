"""MCP wire helpers: success payloads and structured refusals (moved from mcp_server)."""

from __future__ import annotations

import json

from mcp_types import CallToolResult, TextContent

from zhao import write
from zhao.mcp_surface import check_block
from zhao.paths import OutsideRepoError, resolve_target


def _ok(payload) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])


_MESSAGES = {
    "python_target_missing": "Declare project.requires-python or set ZHAO_PYTHON_TARGET=3.<minor>. See validation.python_validation and error.detail.",
    "python_target_invalid": "The declared Python minimum or override is invalid. See error.detail.",
    "python_validator_unavailable": "The requested Python syntax validator is unavailable. See error.detail for the target and installation command.",
    "missing_file": "The file does not exist under the active root (read never consults the index).",
    "not_a_file": "The path is a directory, not a regular file.",
    "binary_file": "The file contains NUL bytes, so it is treated as binary and not read as text.",
    "no_active_repo": "No repo is active on this connection. Call activate_repo with the ABSOLUTE repo path first.",
    "unknown_target": "Target not found; error.detail says exactly what is missing. name_path is exact ('func', 'Class', 'Class/method'); text_edit find must match exactly. Re-read (outline/inspect/where) and retry.",
    "ambiguous_target": "name_path matches more than one symbol. Pick one of error.candidates.",
    "stale_revision": "The target changed since you read it, or your revision pin is old. Re-read it (inspect/outline gives the current revision and symbol_revision) and retry.",
    "syntax_rejected": "The result would not compile/parse, so nothing was written. error.detail gives line, column and reason; fix the code and retry.",
    "check_failed": "The container check blocked the write. See check for diagnostics.",
    "check_unavailable": "The container check could not run (Docker missing or not running). See error.detail.",
    "unindexed_file": "The file is not indexed. Zhao indexes git-tracked and untracked-but-not-ignored files with a supported extension; see error.detail.",
    "store_locked": (
        "Another client session or the zhao-mcp server already serving this repo "
        "holds its store lock. Retry activate_repo once that client releases, or "
        "address the repo the server already holds by passing root=<absolute repo "
        "path> on calls instead of re-activating. Calls that name another root are "
        "unaffected."
    ),
    "outside_active_root": "The target path resolves outside the repo this session activated. Address files inside that root, or activate the repo that owns the file.",
    "ambiguous_root": "Several repos are active on this connection. Pass root=<absolute repo path> (one of error.roots).",
    "invalid_path": "activate_repo needs the ABSOLUTE path of an existing repository directory. See error.detail.",
    "overlapping_root": "This path is inside (or contains) a root this connection already holds. Keep using that root (error.roots) instead.",
    "invalid_position": "position must be 'before' or 'after'.",
    "no_definition": "code must contain complete definitions (def/class line included).",
    "name_mismatch": "The definition in code has a different name than name_path. replace_body keeps names; use rename to rename.",
    "invalid_name": "new_name is not a valid identifier for this language (or is a keyword).",
    "invalid_op": "An apply_batch op is malformed (unknown op or key, missing required key). error.detail names the op index.",
    "collision": "The new name (or, for create_file, the path) already exists. See error.detail.",
    "has_callers": "Callers still reference this definition (error.callers). Update or remove them first, or do both in one apply_batch.",
    "not_owner": "The newest edit to this file was made by another session. Undo your own edit by its batch_id.",
    "batch_member": "The newest edit to this file belongs to a multi-file batch. Undo the whole batch with batch_id (error.detail).",
    "ambiguous_match": "find occurs more than once. Include more surrounding text so it occurs exactly once (error.occurrences).",
    "invalid_arguments": "Missing or mistyped arguments (error.detail lists each field). Check the tool's input schema and retry.",
    "internal_error": "Unexpected server error (logged server-side). A write may or may not have landed: re-read the target (inspect/diagnostics) before retrying. See error.detail.",
}


def _rel_or_refusal(repo, path: str):
    """Normalize ``path`` to the repo-relative graph key before any I/O.

    Read tools share the write tools' active-root resolver (issue #75):
    ``(relative, None)`` on success, or ``(None, outside_active_root)`` for a
    traversal, out-of-root absolute, escaping symlink, or unresolvable path.
    """
    try:
        rel, _target = resolve_target(repo.root, path)
    except OutsideRepoError:
        return None, _err("outside_active_root")
    return rel, None


def _disk_revision(repo, path: str) -> str | None:
    source = write._read_pre_image(repo.root / path)
    return write._sha(source) if source is not None else None


def _write_refusal(res) -> CallToolResult:
    validation = res.validation if res.error_code == "syntax_rejected" or res.validation.python else None
    return _err(
        res.error_code, candidates=res.candidates or None, validation=validation,
        callers=res.callers or None, occurrences=res.occurrences or None,
        check=getattr(res, "check", None), detail=getattr(res, "detail", None),
    )


def not_found_detail(rel: str, name_path: str, symbols: list[dict]) -> str:
    """Why a name_path is missing, with the nearest real names."""
    leaf = name_path.replace(".", "/").rsplit("/", 1)[-1]
    near = [s["name_path"] for s in symbols if s["name_path"].rsplit("/", 1)[-1] == leaf]
    msg = f"no def/class '{name_path}' in {rel}."
    if near:
        msg += f" Did you mean: {', '.join(near[:5])}?"
    else:
        msg += (" Module-level variables/constants are not symbols: edit them "
                "with text_edit. outline lists every symbol of the file.")
    return msg


def undo_detail(j, repo, code: str, *, batch_id: str | None = None, path: str | None = None):
    """Name the file(s) blocking an undo, and say whether they changed or vanished."""
    if code == "unknown_target":
        return (f"no journaled edit for batch {batch_id}" if batch_id
                else f"no journaled edit for {path} (it may have been undone already)")
    if code != "stale_revision":
        return None
    if batch_id:
        rows = j.conn.execute(
            "SELECT path, post_revision FROM undo_entries WHERE batch_id = ?", (batch_id,)
        ).fetchall()
    else:
        rows = j.conn.execute(
            "SELECT path, post_revision FROM undo_entries WHERE path = ? ORDER BY id DESC LIMIT 1",
            (path,),
        ).fetchall()
    blocked = []
    for rel, post in rows:
        source = write._read_pre_image(repo.root / rel)
        if source is None:
            blocked.append(f"{rel} was deleted")
        elif write._sha(source) != post:
            blocked.append(f"{rel} changed after this edit")
    if not blocked:
        return None
    return "; ".join(blocked) + (". Undo the later edits first, or restore the file, then retry"
                                 " (nothing was restored).")


def _val(v: write.Validation) -> dict:
    return {
        "ok": v.ok,
        "errors": [{"start_byte": r.start_byte, "end_byte": r.end_byte} for r in v.errors],
        **({'python_validation': v.python} if v.python is not None else {}),
    }


def _err(
    code: str,
    candidates=None,
    validation=None,
    *,
    callers=None,
    occurrences=None,
    uncertainty=None,
    check=None,
    roots=None,
    detail: str | None = None,
) -> CallToolResult:
    """Structured refusal; actionable attachments live INSIDE ``error``.

    ``candidates`` (frozen M2 shape), plus the M3.2/M3.3 attachments callers,
    occurrences and uncertainty, are siblings of code/message. syntax_rejected
    keeps its top-level ``validation`` sibling (frozen M2 envelope).
    """
    envelope: dict = {"error": {"code": code, "message": _MESSAGES.get(code, code)}}
    if candidates:
        envelope["error"]["candidates"] = candidates
    if callers:
        envelope["error"]["callers"] = callers
    if occurrences:
        envelope["error"]["occurrences"] = occurrences
    if uncertainty:
        envelope["error"]["uncertainty"] = uncertainty
    if roots:
        envelope["error"]["roots"] = roots
    if detail:
        envelope["error"]["detail"] = detail
    if validation is not None:  # syntax_rejected: top-level sibling of error
        envelope["validation"] = _val(validation)
    envelope.update(check_block(check))
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(envelope))], is_error=True
    )
