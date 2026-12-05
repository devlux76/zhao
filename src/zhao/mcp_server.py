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
import os
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import ValidationError

from zhao import read, write
from zhao.indexer import index_repo
from zhao.journal import (
    UndoResult, open_repo_journal, peek_last, undo_batch, undo_last,
)
from zhao.mcp_session import (
    AmbiguousRootError, InvalidRootError, OverlappingRootError, activate as activate_session,
    get_active as _get_active, set_transport_mode, status_repo,
)
from zhao.mcp_docs import DOCS, INSTRUCTIONS
from zhao.mcp_swarm import owned_batches, serialized
from zhao.paths import OutsideRepoError, resolve_target
from zhao.state import default_state_dir
from zhao.mcp_wire import (
    _MESSAGES, _disk_revision, _err, _ok, _rel_or_refusal, _val, _write_refusal,
    not_found_detail, undo_detail,
)  # noqa: F401  (_MESSAGES re-exported)

SURFACE = 1

_LOOP = INSTRUCTIONS  # mcp_docs: one place for agent-facing text

server = MCPServer(name="zhao", version="0.0.0", instructions=_LOOP)


# --- swarm safety wrapper -----------------------------------------------------
# Every tool registered on ``server`` (here and in mcp_surface) runs through
# mcp_swarm.serialized: per-repo lock, disk reconcile, implicit pins, undo
# ownership and structured internal errors (see mcp_swarm's docstring).

_register_tool = server.tool


def _serialized_tool(*args, **kwargs):
    register = _register_tool(*args, **kwargs)
    name = kwargs.get("name")
    return lambda fn: register(
        serialized(name or fn.__name__, fn, state_dir=lambda: _state_dir(), err=_err)
    )


server.tool = _serialized_tool
_sdk_call_tool = server.call_tool


async def _call_tool(name, arguments, context=None):
    """#181: schema/argument errors (missing or mistyped args) become a
    structured invalid_arguments refusal instead of raw pydantic text."""
    try:
        return await _sdk_call_tool(name, arguments, context)
    except ToolError as exc:
        cause = exc.__cause__
        if isinstance(exc, UnexpectedToolError) or not isinstance(cause, ValidationError):
            raise
        problems = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in cause.errors()]
        return _err("invalid_arguments", detail="; ".join(problems)[:500])


server.call_tool = _call_tool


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
    description=DOCS["activate_repo"],
    structured_output=False,
)
def activate_repo(ctx: Context, path: str) -> CallToolResult:
    try:
        repo = activate_session(ctx, path, _state_dir())
    except InvalidRootError as exc:
        return _err("invalid_path", detail=str(exc))
    except OverlappingRootError as exc:
        return _err("overlapping_root", roots=exc.roots, detail=str(exc))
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
    description=DOCS["status"],
    structured_output=False,
)
def status(ctx: Context, root: str | None = None) -> CallToolResult:
    try:
        repo, roots = status_repo(ctx, root, _state_dir())
    except AmbiguousRootError as exc:
        return _err("ambiguous_root", roots=exc.roots)
    except read.StoreLockedError as exc:
        return _err("store_locked", detail=str(exc))
    mine = owned_batches(ctx)[-20:]
    if root is not None and repo is None:
        return _no_active()
    if repo is None:
        return _ok({"files": 0, "symbols": 0, "refs": 0, "unresolved": 0, "dynamic": 0,
                    "external": 0, "stale": [], "surface": SURFACE, "repo": None,
                    "roots": roots, "my_batches": mine})
    return _ok({**read.status(repo), "surface": SURFACE, "repo": str(repo.root),
                "roots": roots, "my_batches": mine})


@server.tool(
    name="outline",
    annotations=ToolAnnotations(read_only_hint=True),
    description=DOCS["outline"],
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
    description=DOCS["inspect"],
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
        return _err("unknown_target", detail=not_found_detail(rel, name_path, symbols))
    if len(matches) > 1:
        return _err("ambiguous_target", candidates=write._candidates(rel, matches))
    return _ok({**matches[0], "revision": rev})


@server.tool(
    name="where",
    annotations=ToolAnnotations(read_only_hint=True),
    description=DOCS["where"],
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
    description=DOCS["uses"],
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
    description=DOCS["impact"],
    structured_output=False,
)
def impact(
    ctx: Context, name_path: str, depth: int = 3, detailed: bool = False, root: str | None = None
) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    return _ok(read.impact(repo, name_path, depth, detailed))


@server.tool(
    name="search",
    annotations=ToolAnnotations(read_only_hint=True),
    description=DOCS["search"],
    structured_output=False,
)
def search(
    ctx: Context, query: str, limit: int = 20, path: str | None = None, root: str | None = None
) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    return _ok(read.search(repo, query, max(1, min(int(limit), 200)), path))


@server.tool(
    name="diagnostics",
    annotations=ToolAnnotations(read_only_hint=True),
    description=DOCS["diagnostics"],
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
    name="read",
    annotations=ToolAnnotations(read_only_hint=True),
    description=DOCS["read"],
    structured_output=False,
)
def read_file(ctx: Context, path: str, offset: int = 1, limit: int = 200,
              root: str | None = None) -> CallToolResult:
    repo, refusal = _active_or_refusal(ctx, root)
    if refusal is not None:
        return refusal
    rel, refusal = _rel_or_refusal(repo, path)
    if refusal is not None:
        return refusal
    out = read.read_file(repo, rel, offset, limit)
    if isinstance(out, str):
        return _err(out)
    return _ok(out)


@server.tool(
    name="replace_body",
    description=DOCS["replace_body"],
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
    description=DOCS["undo"],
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
    detail = None
    by_batch = bool(batch_id)
    try:
        if by_batch:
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
            if not res.ok:
                detail = undo_detail(j, repo, res.error_code, batch_id=batch_id)
        elif path:
            try:
                rel, target = resolve_target(repo.root, path)
            except OutsideRepoError:
                return _err("outside_active_root")
            row = j.conn.execute(
                "SELECT batch_id FROM undo_entries WHERE path = ? ORDER BY id DESC LIMIT 1",
                (rel,),
            ).fetchone()
            batch_id = row[0] if row else None
            res = undo_last(j, repo, rel) if apply else peek_last(j, repo, rel)
            if not res.ok:
                detail = undo_detail(j, repo, res.error_code, path=rel)
        else:
            return _err("unknown_target", detail="pass batch_id (preferred) or path")
    finally:
        j.conn.close()
    if not res.ok:
        return _err(res.error_code, detail=detail)
    payload = {"ok": True, "revision": res.revision, "error_code": None, "batch_id": batch_id}
    if apply:
        payload["paths" if by_batch else "path"] = (
            [str(t) for _, t in targets] if by_batch else str(target)
        )
    return _ok(payload)


@server.tool(
    name="reindex",
    description=DOCS["reindex"],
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
