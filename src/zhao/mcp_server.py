"""MCP stdio server (m2.md §3.4) — surface:1, one active repo per session.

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
import functools
import inspect as _inspect
import os
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations

from zhao import read, write
from zhao.indexer import index_repo
from zhao.journal import (
    UndoResult, open_repo_journal, peek_last, undo_batch, undo_last,
)
from zhao.mcp_session import (
    AmbiguousRootError, activate as activate_session, call_lock, call_lock_key,
    get_active as _get_active, set_transport_mode, status_repo,
)
from zhao.paths import OutsideRepoError, resolve_target
from zhao.state import default_state_dir
from zhao.mcp_wire import (
    _MESSAGES, _disk_revision, _err, _ok, _rel_or_refusal, _val, _write_refusal,
)  # noqa: F401  (_MESSAGES re-exported)

SURFACE = 1

_LOOP = (
    "Zhao loop: navigate (where/outline/uses/impact/search) -> address by "
    "name_path (inspect) -> replace_body PREVIEW first (apply=false dry-run) -> "
    "apply=true -> validate (diagnostics). Refusals are structured and "
    "actionable: re-read and retry. Never emit line numbers/diffs as input."
)

server = MCPServer(name="zhao", version="0.0.0", instructions=_LOOP)


# --- per-repo call serialization ---------------------------------------------
# Every tool registered on ``server`` (here and in mcp_surface) is wrapped so the
# WHOLE call runs under its target repo's RLock (see mcp_session docstring).
# activate_repo locks on ``path``, check on ``repo_path``, everything else on
# the root the call will resolve to.

_PATH_ARG = {"activate_repo": "path", "check": "repo_path"}


def _serialized(name: str, fn):
    if _inspect.iscoroutinefunction(fn):  # every Zhao tool is sync; keep it so
        raise TypeError(f"tool {name} must be sync to be serialized")
    sig = _inspect.signature(fn)
    path_arg = _PATH_ARG.get(name)

    @functools.wraps(fn)
    def call(*args, **kwargs):
        bound = sig.bind_partial(*args, **kwargs).arguments
        if path_arg is not None:
            raw = bound.get(path_arg)
            key = str(Path(raw).resolve()) if isinstance(raw, str) and raw else None
        else:
            key = call_lock_key(bound.get("ctx"), bound.get("root"), _state_dir())
        with call_lock(key):
            return fn(*args, **kwargs)

    return call


_register_tool = server.tool


def _serialized_tool(*args, **kwargs):
    register = _register_tool(*args, **kwargs)
    name = kwargs.get("name")
    return lambda fn: register(_serialized(name or fn.__name__, fn))


server.tool = _serialized_tool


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


# --- wire helpers ------------------------------------------------------------


def _no_active() -> CallToolResult:
    return _err("no_active_repo")


def _active_or_refusal(ctx: Context, root: str | None = None):
    """(repo, None) or (None, structured refusal) for the caller's active repo."""
    try:
        repo = _get_active(ctx, root, _state_dir())
    except AmbiguousRootError as exc:
        return None, _err("ambiguous_root", roots=exc.roots)
    except read.StoreLockedError as exc:
        return None, _err("store_locked", detail=str(exc))
    if repo is None:
        return None, _no_active()
    return repo, None


# --- tools -------------------------------------------------------------------


@server.tool(
    name="activate_repo",
    description=(
        "Activate a repository: open, index (bulk cold / incremental warm) and "
        "add it to the roots active on THIS connection. START HERE — the "
        "navigate -> address -> edit -> validate loop needs one. Several repos "
        "may be active here; only this connection switches and earlier roots "
        "stay held, so pass root=<absolute repo path> when more than one is "
        "active. Returns {repo, files, symbols, refs, unresolved, external, "
        "stale}. An unreadable store is quarantined and rebuilt (`rebuilt`)."
    ),
    structured_output=False,
)
def activate_repo(ctx: Context, path: str) -> CallToolResult:
    try:
        repo = activate_session(ctx, path, _state_dir())
    except read.StoreLockedError as exc:
        # m3.md §3.5 (bug 0c93f84): bounded wait expired. Carry the lock path
        # and wait budget (#84) so the refusal is actionable, not a slogan.
        return _err("store_locked", detail=str(exc))
    payload = {"repo": str(repo.root), **read.status(repo)}
    if repo.rebuilt:
        payload["rebuilt"] = repo.rebuilt
    return _ok(payload)


@server.tool(
    name="status",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Report the active repo's index counts {files, symbols, refs, unresolved, "
        "external, stale} plus surface version and repo path. Before activation "
        "returns an honest empty state (repo:null, zero counts), not an error. "
        "Check stale here before editing."
    ),
    structured_output=False,
)
def status(ctx: Context, root: str | None = None) -> CallToolResult:
    try:
        repo, roots = status_repo(ctx, root, _state_dir())
    except read.StoreLockedError as exc:
        return _err("store_locked", detail=str(exc))
    if root is not None and repo is None:
        return _no_active()
    if repo is None:
        return _ok({"files": 0, "symbols": 0, "refs": 0, "unresolved": 0, "external": 0,
                    "stale": [], "surface": SURFACE, "repo": None, "roots": roots})
    return _ok({**read.status(repo), "surface": SURFACE, "repo": str(repo.root), "roots": roots})


@server.tool(
    name="outline",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Navigate: list a file's symbols (name_path, kind, byte ranges) sorted by "
        "position with their indexed revision. Stale files require reindexing."
    ),
    structured_output=False,
)
def outline(ctx: Context, path: str, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    rel, refusal = _rel_or_refusal(repo, path)
    if refusal is not None:
        return refusal
    rev, symbols = read.indexed_outline(repo, rel)
    if rev is None:
        return _err("unindexed_file")
    if _disk_revision(repo, rel) != rev:
        return _err("stale_revision")
    return _ok({"file": rel, "revision": rev, "symbols": symbols})


@server.tool(
    name="inspect",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Address: fetch one symbol's record and indexed revision by path and "
        "name_path. Refuses stale files, missing targets, and ambiguous targets."
    ),
    structured_output=False,
)
def inspect(ctx: Context, path: str, name_path: str, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    rel, refusal = _rel_or_refusal(repo, path)
    if refusal is not None:
        return refusal
    rev, symbols = read.indexed_outline(repo, rel)
    if rev is None:
        return _err("unindexed_file")
    if _disk_revision(repo, rel) != rev:
        return _err("stale_revision")
    matches = [s for s in symbols if s["name_path"] == name_path]
    if not matches:
        return _err("unknown_target")
    if len(matches) > 1:
        return _err("ambiguous_target", candidates=write._candidates(rel, matches))
    return _ok({**matches[0], "revision": rev})


@server.tool(
    name="where",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Navigate: find where a name is defined across files (exact name_path "
        "or last-segment match; a bare name also matches every Mod/name/arity "
        "and a bare tail matches dotted modules; exact matches rank first). "
        "Returns the read-core symbol list. Locate a target "
        "here, then address it with inspect."
    ),
    structured_output=False,
)
def where(ctx: Context, name: str, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    return _ok(read.where(repo, name))


@server.tool(
    name="uses",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Navigate: list resolved call sites targeting a name_path "
        "({file, in_symbol, start_byte, end_byte}). See who depends on a symbol "
        "before editing, and verify a new call resolved after apply. Elixir "
        "includes synthesized GenServer/gen_statem behaviour-callback dispatch "
        "(uses/impact of handle_call/3 etc. report the client-API callers)."
    ),
    structured_output=False,
)
def uses(ctx: Context, name_path: str, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    return _ok(read.uses(repo, name_path))


@server.tool(
    name="impact",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Navigate: layered users-of-users BFS from a name_path (depth, default 3). "
        "Returns layers of dependent name_paths. Gauge the blast radius of an "
        "edit before applying. Elixir includes synthesized GenServer/gen_statem "
        "behaviour-callback dispatch (editing a callback sees its runtime callers)."
    ),
    structured_output=False,
)
def impact(ctx: Context, name_path: str, depth: int = 3, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    return _ok(read.impact(repo, name_path, depth))


@server.tool(
    name="search",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Navigate: identifier search over symbol name_paths (case-insensitive, "
        "prefix-aware). Returns ranked hits with score. Discover a target when "
        "you only know part of its name."
    ),
    structured_output=False,
)
def search(ctx: Context, query: str, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    return _ok(read.search(repo, query))


@server.tool(
    name="diagnostics",
    annotations=ToolAnnotations(read_only_hint=True),
    description=(
        "Validate: report a file's parse_errors (live reparse), unresolved "
        "refs and external refs (stdlib/dependency remote calls, bug 5f38e6d), "
        "wrapped with the file revision. Use after an edit to confirm the file "
        "parses and refs resolve. Read-only."
    ),
    structured_output=False,
)
def diagnostics(ctx: Context, path: str, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    rel, refusal = _rel_or_refusal(repo, path)
    if refusal is not None:
        return refusal
    indexed_rev = read.indexed_outline(repo, rel)[0]
    if indexed_rev is None:
        return _err("unindexed_file")
    source = write._read_pre_image(repo.root / rel)
    if source is None:
        return _err("stale_revision")
    disk_rev = write._sha(source)
    return _ok({
        **read.diagnostics(repo, rel, source), "revision": disk_rev,
        "indexed_revision": indexed_rev, "graph_stale": disk_rev != indexed_rev,
    })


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
    ctx: Context,
    path: str,
    name_path: str,
    code: str,
    revision: str | None = None,
    indent: str = "    ",
    apply: bool = False,
    check: bool = False,
    root: str | None = None,
) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    try:
        rel, target = resolve_target(repo.root, path)
    except OutsideRepoError:
        return _err("outside_active_root")
    if apply:
        res = write.apply_replace_body(repo, rel, name_path, code, revision, indent, check=check)
        if not res.applied:
            return _write_refusal(res)
        return _ok(
            {"applied": True, "path": str(target), "new_revision": res.new_revision,
             "batch_id": res.batch_id, "diff": res.diff,
             "bytes_changed": res.bytes_changed,
             "validation": _val(res.validation), **check_block(res.check)}
        )
    res = write.preview_replace_body(repo, rel, name_path, code, revision, indent)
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
    ctx: Context,
    path: str | None = None,
    batch_id: str | None = None,
    apply: bool = False,
    root: str | None = None,
) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    j = open_repo_journal(Path(repo.graph.db.database_path))
    try:
        if batch_id:
            rows = j.conn.execute(
                "SELECT path FROM undo_entries WHERE batch_id = ? ORDER BY id",
                (batch_id,),
            ).fetchall()
            try:
                targets = [resolve_target(repo.root, row[0]) for row in rows]
            except OutsideRepoError:
                return _err("outside_active_root")
            res = (
                undo_batch(j, repo, batch_id)
                if apply else _peek_batch(j, repo, batch_id)
            )
        elif path:
            try:
                rel, target = resolve_target(repo.root, path)
            except OutsideRepoError:
                return _err("outside_active_root")
            res = undo_last(j, repo, rel) if apply else peek_last(j, repo, rel)
        else:
            return _err("unknown_target")
    finally:
        j.conn.close()
    if not res.ok:
        return _err(res.error_code)
    payload = {"ok": True, "revision": res.revision, "error_code": None}
    if apply:
        payload["paths" if batch_id else "path"] = (
            [str(t) for _, t in targets] if batch_id else str(target)
        )
    return _ok(payload)


@server.tool(
    name="reindex",
    description=(
        "Refresh the index incrementally after external file changes; clears "
        "stale and updates the graph (resolution preserved). Returns {files, "
        "symbols, refs, unresolved, external, stale}. Use when status reports "
        "stale files you did not edit through replace_body."
    ),
    structured_output=False,
)
def reindex(ctx: Context, root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    index_repo(repo.root, repo.graph)
    return _ok(read.status(repo))


from zhao.mcp_surface import check_block, register_surface  # noqa: E402

register_surface(
    server, active_or_refusal=_active_or_refusal, no_active=_no_active,
    ok=_ok, err=_err, val=_val, write_refusal=_write_refusal,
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
    set_transport_mode(http=args.http)
    if args.http:
        asyncio.run(server.run_streamable_http_async(host=args.host, port=args.port))
    else:
        asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()
