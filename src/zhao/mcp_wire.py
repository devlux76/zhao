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
    "no_active_repo": "No repo is active. Call activate_repo first.",
    "unknown_target": "name_path was not found. Re-read outline/where/inspect and retry with an exact target.",
    "ambiguous_target": "name_path matches more than one symbol. Disambiguate using the attached candidates.",
    "stale_revision": "The disk, index, or pinned revision differs. Check status, reindex if stale, and re-read before retrying an edit.",
    "syntax_rejected": "The replacement body does not parse. Fix the code (see validation.errors) and retry.",
    "check_failed": "The container check blocked the write. See check for diagnostics.",
    "unindexed_file": "The path is not in the index. Run activate_repo or reindex, then retry.",
    "store_locked": (
        "Another client session or the zhao-mcp server already serving this repo "
        "holds its store lock. Retry activate_repo once that client releases, or "
        "address the repo the server already holds by passing root=<absolute repo "
        "path> on calls instead of re-activating. Calls that name another root are "
        "unaffected."
    ),
    "outside_active_root": "The target path resolves outside the repo this session activated. Address files inside that root, or activate the repo that owns the file.",
    "ambiguous_root": "Several repos are active on this connection. Pass root=<absolute repo path> to name the one this call is for.",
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
    validation = res.validation if res.error_code == "syntax_rejected" else None
    return _err(
        res.error_code, candidates=res.candidates or None, validation=validation,
        callers=res.callers or None, occurrences=res.occurrences or None,
        check=getattr(res, "check", None),
    )


def _val(v: write.Validation) -> dict:
    return {
        "ok": v.ok,
        "errors": [{"start_byte": r.start_byte, "end_byte": r.end_byte} for r in v.errors],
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
