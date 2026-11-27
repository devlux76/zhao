"""MCP stdio server (m2.md §3.4) — surface:1, one active repo per process.

Entry: ``python -m zhao.mcp_server`` (console script ``zhao-mcp``).
Drive it with the official ``mcp`` SDK client over stdio. The state dir is
``ZHAO_STATE_DIR`` when set, else ``GLYPHON_STATE_DIR`` for pre-rebrand
installations, else ``default_state_dir()`` (hermetic tests point it at a
tmp dir).

Wire contract (m2.md §3.4 "Resolved shapes (M2.2 red phase)"): every tool
returns a single JSON payload as the FIRST TextContent. Success ⇒
``isError=False``; a refusal ⇒ ``isError=True`` with
``{error: {code, message, candidates?}}`` (syntax_rejected also carries a
top-level ``validation`` sibling of ``error``).

SDK note (mcp 2.3.0, probed): ``raise ToolError(json)`` does NOT yield clean
JSON — ``Tool.run`` re-wraps it as ``"Error executing tool <name>: <json>"``
(tools/base.py), and a raw ``list`` return is unrolled into one content block
per item. Both break "first TextContent.text parses as the payload". So every
tool returns a ``CallToolResult`` directly (a documented pass-through in
``FuncMetadata.convert_result``), giving exact control of the wire shape.

Resolution preservation (m2.md §4): apply/undo/reindex all run the M1
incremental indexer + resolution refresh (write.py / journal.py already do),
so a new call created by an edit becomes a resolved USES edge and existing
cross-file uses survive. Zhao is graph + resolution + AST editing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from zhao import read, write
from zhao.indexer import index_repo
from zhao.journal import (
    UndoResult, open_repo_journal, peek_last, recover, undo_batch, undo_last,
)
from zhao.state import default_state_dir

SURFACE = 1

_LOOP = (
    "Zhao loop: navigate (where/outline/uses/impact/search) -> address by "
    "name_path (inspect) -> replace_body PREVIEW first (apply=false dry-run) -> "
    "apply=true -> validate (diagnostics). Refusals are structured and "
    "actionable: re-read and retry. Never emit line numbers/diffs as input."
)

server = MCPServer(name="zhao", version="0.0.0", instructions=_LOOP)

# One active repo per process. Re-activation closes the previous Ladybug handle
# first (two live handles on one store corrupt it).
_active: read.Repo | None = None


# --- state / handle helpers --------------------------------------------------


def _env(name: str, legacy: str, default: str) -> str:
    """Read ``name``, falling back to the pre-rebrand ``legacy`` variable."""
    if name in os.environ:
        return os.environ[name]
    if legacy in os.environ:
        return os.environ[legacy]
    return default


def _state_dir() -> Path:
    env = _env("ZHAO_STATE_DIR", "GLYPHON_STATE_DIR", "")
    return Path(env) if env else default_state_dir()


def _close_active() -> None:
    global _active
    if _active is None:
        return
    g = _active.graph
    try:
        g.conn.close()
    finally:
        g.db.close()
    _active = None


def _store_dir(repo: read.Repo) -> Path:
    """Directory holding the Ladybug store FILE (the journal's home)."""
    return Path(repo.graph.db.database_path).parent


# --- wire helpers ------------------------------------------------------------


def _ok(payload) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])


_MESSAGES = {
    "no_active_repo": "No repo is active. Call activate_repo first.",
    "unknown_target": "name_path was not found. Re-read outline/where/inspect and retry with an exact target.",
    "ambiguous_target": "name_path matches more than one symbol. Disambiguate using the attached candidates.",
    "stale_revision": "The file changed since the pinned revision. Re-read for the current revision and retry.",
    "syntax_rejected": "The replacement body does not parse. Fix the code (see validation.errors) and retry.",
    "check_failed": "The container check blocked the write. See check for diagnostics.",
    "unindexed_file": "The path is not in the index. Run activate_repo or reindex, then retry.",
    "store_locked": "Another process holds this repo's store lock. Wait for it to finish (serialize calls), then retry activate_repo.",
}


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
    if validation is not None:  # syntax_rejected: top-level sibling of error
        envelope["validation"] = _val(validation)
    envelope.update(check_block(check))
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(envelope))], is_error=True
    )


def _no_active() -> CallToolResult:
    return _err("no_active_repo")


def _write_refusal(res) -> CallToolResult:
    validation = res.validation if res.error_code == "syntax_rejected" else None
    return _err(
        res.error_code, candidates=res.candidates or None, validation=validation,
        callers=res.callers or None, occurrences=res.occurrences or None,
        check=getattr(res, "check", None),
    )


def _disk_revision(repo: read.Repo, path: str) -> str | None:
    return write.file_revision(repo, path) if (repo.root / path).is_file() else None


# --- tools -------------------------------------------------------------------


@server.tool(
    name="activate_repo",
    description=(
        "Activate a repository (one active repo per process): open its graph and "
        "index it (bulk cold / incremental warm). START HERE — the navigate -> "
        "address -> edit -> validate loop needs an active repo. Returns {repo, "
        "files, symbols, refs, unresolved, stale}. Re-activating closes the "
        "previous graph handle first."
    ),
    structured_output=False,
)
def activate_repo(path: str) -> CallToolResult:
    global _active
    _close_active()
    try:
        repo = read.activate_repo(Path(path), state_dir=_state_dir())
    except read.StoreLockedError:
        # m3.md §3.5 (bug 0c93f84): the store lock stayed held past the bounded
        # wait. Structured refusal; the previous handle is already closed.
        return _err("store_locked")
    recover(repo)  # m3.md §3.6: reconcile interrupted writes BEFORE indexing
    index_repo(repo.root, repo.graph)
    _active = repo
    return _ok({"repo": str(repo.root), **read.status(repo)})


@server.tool(
    name="status",
    description=(
        "Report the active repo's index counts {files, symbols, refs, unresolved, "
        "stale} plus surface version and repo path. Before activation returns an "
        "honest empty state (repo:null, zero counts), not an error. Check stale "
        "here before editing."
    ),
    structured_output=False,
)
def status() -> CallToolResult:
    if _active is None:
        return _ok(
            {"files": 0, "symbols": 0, "refs": 0, "unresolved": 0,
             "stale": [], "surface": SURFACE, "repo": None}
        )
    return _ok({**read.status(_active), "surface": SURFACE, "repo": str(_active.root)})


@server.tool(
    name="outline",
    description=(
        "Navigate: list a file's symbols (name_path, kind, byte ranges) sorted by "
        "position, wrapped with the file revision (sha256 of disk bytes). Use it "
        "to address a target by name_path before replace_body. Read-only."
    ),
    structured_output=False,
)
def outline(path: str) -> CallToolResult:
    if _active is None:
        return _no_active()
    rev = _disk_revision(_active, path)
    if rev is None:
        return _err("unindexed_file")
    return _ok({"file": path, "revision": rev, "symbols": read.outline(_active, path)})


@server.tool(
    name="inspect",
    description=(
        "Address: fetch one symbol's full record by name_path within a file "
        "(path), plus the file revision. Confirms the exact target "
        "(body_start/body_end) before editing. unknown_target if absent; "
        "ambiguous_target if more than one match."
    ),
    structured_output=False,
)
def inspect(path: str, name_path: str) -> CallToolResult:
    if _active is None:
        return _no_active()
    rev = _disk_revision(_active, path)
    if rev is None:
        return _err("unindexed_file")
    try:
        sym = read.inspect_symbol(_active, name_path, file=path)
    except ValueError:
        matches = [s for s in read.outline(_active, path) if s["name_path"] == name_path]
        return _err("ambiguous_target", candidates=write._candidates(path, matches))
    if sym is None:
        return _err("unknown_target")
    return _ok({**sym, "revision": rev})


@server.tool(
    name="where",
    description=(
        "Navigate: find where a name is defined across files (exact name_path or "
        "last-segment match). Returns the read-core symbol list. Locate a target "
        "here, then address it with inspect."
    ),
    structured_output=False,
)
def where(name: str) -> CallToolResult:
    if _active is None:
        return _no_active()
    return _ok(read.where(_active, name))


@server.tool(
    name="uses",
    description=(
        "Navigate: list resolved call sites targeting a name_path "
        "({file, in_symbol, start_byte, end_byte}). See who depends on a symbol "
        "before editing, and verify a new call resolved after apply."
    ),
    structured_output=False,
)
def uses(name_path: str) -> CallToolResult:
    if _active is None:
        return _no_active()
    return _ok(read.uses(_active, name_path))


@server.tool(
    name="impact",
    description=(
        "Navigate: layered users-of-users BFS from a name_path (depth, default 3). "
        "Returns layers of dependent name_paths. Gauge the blast radius of an "
        "edit before applying."
    ),
    structured_output=False,
)
def impact(name_path: str, depth: int = 3) -> CallToolResult:
    if _active is None:
        return _no_active()
    return _ok(read.impact(_active, name_path, depth))


@server.tool(
    name="search",
    description=(
        "Navigate: identifier search over symbol name_paths (case-insensitive, "
        "prefix-aware). Returns ranked hits with score. Discover a target when "
        "you only know part of its name."
    ),
    structured_output=False,
)
def search(query: str) -> CallToolResult:
    if _active is None:
        return _no_active()
    return _ok(read.search(_active, query))


@server.tool(
    name="diagnostics",
    description=(
        "Validate: report a file's parse_errors (live reparse) and unresolved "
        "refs, wrapped with the file revision. Use after an edit to confirm the "
        "file parses and refs resolve. Read-only."
    ),
    structured_output=False,
)
def diagnostics(path: str) -> CallToolResult:
    if _active is None:
        return _no_active()
    rev = _disk_revision(_active, path)
    if rev is None:
        return _err("unindexed_file")
    return _ok({**read.diagnostics(_active, path), "revision": rev})


@server.tool(
    name="replace_body",
    description=(
        "Edit a symbol's body by name_path. PREVIEW FIRST: apply=false (the "
        "default) is a dry-run returning {ok, diff, bytes_changed, validation} "
        "and mutating nothing — always preview before you apply. apply=true "
        "writes atomically, journals the pre-image and reindexes (resolution "
        "preserved); returns {applied, new_revision, batch_id, diff, "
        "bytes_changed, validation}. The preview is a promise: apply's "
        "diff/bytes_changed/validation match the preview. Refusals "
        "(unknown_target/ambiguous_target/stale_revision/syntax_rejected/"
        "unindexed_file) are structured and actionable — re-read and retry; "
        "never apply broken syntax. Pin revision to guard against concurrent edits."
    ),
    structured_output=False,
)
def replace_body(
    path: str,
    name_path: str,
    code: str,
    revision: str | None = None,
    indent: str = "    ",
    apply: bool = False,
    check: bool = False,
) -> CallToolResult:
    if _active is None:
        return _no_active()
    if apply:
        res = write.apply_replace_body(_active, path, name_path, code, revision, indent, check=check)
        if not res.applied:
            return _write_refusal(res)
        return _ok(
            {"applied": True, "new_revision": res.new_revision, "batch_id": res.batch_id,
             "diff": res.diff, "bytes_changed": res.bytes_changed,
             "validation": _val(res.validation), **check_block(res.check)}
        )
    res = write.preview_replace_body(_active, path, name_path, code, revision, indent)
    if not res.ok:
        return _write_refusal(res)
    return _ok(
        {"ok": True, "diff": res.diff, "bytes_changed": res.bytes_changed,
         "validation": _val(res.validation)}
    )


def _peek_batch(j, repo, batch_id: str) -> UndoResult:
    """Read-only preview of undo_batch: the same all-or-nothing gate, no writes."""
    rows = j.conn.execute(
        "SELECT path, post_revision FROM undo_entries WHERE batch_id = ? ORDER BY id",
        (batch_id,),
    ).fetchall()
    if not rows:
        return UndoResult(ok=False, revision=None, error_code="unknown_target")
    for path, post_revision in rows:
        target = repo.root / path
        if not target.is_file() or write._sha(target.read_bytes()) != post_revision:
            return UndoResult(ok=False, revision=None, error_code="stale_revision")
    return UndoResult(ok=True, revision=None, error_code=None)


@server.tool(
    name="undo",
    description=(
        "Undo an applied edit. Two forms: {path} restores the most recent edit to "
        "one file; {batch_id} restores EVERY file of a cross-file rename batch "
        "(all-or-nothing). apply=false (the default) previews — peeks the journal "
        "and returns {ok, revision, error_code} with the pre_revision that WOULD "
        "be restored, mutating nothing. apply=true restores the pre-image(s) "
        "atomically and reindexes. Refuses unknown_target (no history) or "
        "stale_revision (changed since the batch). Roll back an applied edit "
        "that validated but was wrong."
    ),
    structured_output=False,
)
def undo(
    path: str | None = None, batch_id: str | None = None, apply: bool = False
) -> CallToolResult:
    if _active is None:
        return _no_active()
    j = open_repo_journal(Path(_active.graph.db.database_path))
    try:
        if batch_id:
            res = (
                undo_batch(j, _active, batch_id)
                if apply else _peek_batch(j, _active, batch_id)
            )
        elif path:
            res = undo_last(j, _active, path) if apply else peek_last(j, _active, path)
        else:
            return _err("unknown_target")
    finally:
        j.conn.close()
    if not res.ok:
        return _err(res.error_code)
    return _ok({"ok": True, "revision": res.revision, "error_code": None})


@server.tool(
    name="reindex",
    description=(
        "Refresh the index incrementally after external file changes; clears "
        "stale and updates the graph (resolution preserved). Returns {files, "
        "symbols, refs, unresolved, stale}. Use when status reports stale files "
        "you did not edit through replace_body."
    ),
    structured_output=False,
)
def reindex() -> CallToolResult:
    if _active is None:
        return _no_active()
    index_repo(_active.root, _active.graph)
    return _ok(read.status(_active))


from zhao.mcp_surface import check_block, register_surface  # noqa: E402

register_surface(
    server,
    get_active=lambda: _active,
    no_active=_no_active,
    ok=_ok,
    err=_err,
    val=_val,
    write_refusal=_write_refusal,
)

_DEFAULT_HTTP_HOST = "127.0.0.1"
_DEFAULT_HTTP_PORT = 8765


def main() -> None:
    """stdio by default (console script zhao-mcp); --http serves /mcp."""
    parser = argparse.ArgumentParser(
        prog="zhao-mcp",
        description="Zhao MCP server (stdio by default, or --http transport)",
    )
    parser.add_argument(
        "--http", action="store_true",
        help="serve streamable-HTTP at /mcp instead of stdio",
    )
    parser.add_argument(
        "--host",
        default=_env("ZHAO_HTTP_HOST", "GLYPHON_HTTP_HOST", _DEFAULT_HTTP_HOST),
        help="loopback host for --http (env ZHAO_HTTP_HOST)",
    )
    parser.add_argument(
        "--port", type=int,
        default=int(_env("ZHAO_HTTP_PORT", "GLYPHON_HTTP_PORT", str(_DEFAULT_HTTP_PORT))),
        help="port for --http (env ZHAO_HTTP_PORT)",
    )
    args = parser.parse_args()
    if args.http:
        asyncio.run(server.run_streamable_http_async(host=args.host, port=args.port))
    else:
        asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()
