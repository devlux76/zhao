"""Zhao MCP server: 25 language-neutral tools over stdio (default) or ``--http``.

Imports strictly downward (``mcp_session`` -> core modules). Every repo-scoped
call runs under the shared repo's ``RLock`` so concurrent HTTP sessions never
race on the store.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, ToolAnnotations

from zhao import (
    __version__, checks, committer, embed_index, embedder, indexer, journal, limits, nav,
    paths, plugins,
    store, tx, tx_commit, txn, txstore, vectors,
)
from zhao import mcp_session as ms
from zhao import rename as rename_lib
from zhao import trail as trail_lib
from zhao import tx as tx_engine

SURFACE = 2
_READ_ONLY = ToolAnnotations(read_only_hint=True)
_DEFAULT_HTTP_HOST = "127.0.0.1"
_DEFAULT_HTTP_PORT = 8765

_LOOP = (
    "Zhao loop: activate_repo -> navigate (where/outline/uses/impact/search) -> "
    "address by name_path (inspect) -> edit PREVIEW first (apply=false dry-run) -> "
    "apply=true -> validate (diagnostics). Refusals are structured and actionable: "
    "re-read and retry. Never emit line numbers or diffs as input."
)

server = MCPServer(name="zhao", version=__version__, instructions=_LOOP)


def _locked(exc: store.StoreLockedError) -> CallToolResult:
    return ms.error_result("store_locked", str(exc), detail=str(exc))


def _active(ctx: Context, root: str | None) -> tuple[nav.Repo | None, CallToolResult | None]:
    try:
        repo = ms.get_active(ctx, root, nav.state_dir_default())
    except ms.AmbiguousRootError as exc:
        return None, ms.error_result("ambiguous_root", roots=exc.roots)
    except nav.NavError as exc:
        return None, ms.nav_error_result(exc)
    except store.StoreLockedError as exc:
        return None, _locked(exc)
    if repo is None:
        return None, ms.error_result("no_active_repo")
    return repo, None


def _run(
    ctx: Context, root: str | None, fn: Callable[[nav.Repo], Any], *, write: bool = False,
    read: bool = False, prepare: Callable[[nav.Repo], Any] | None = None,
) -> CallToolResult:
    repo, err = _active(ctx, root)
    if repo is None:
        return err  # type: ignore[return-value]
    try:
        if read:
            prepared = prepare(repo) if prepare is not None else None
            with limits.reads(), store.read_view(repo.store):
                res = fn(repo) if prepare is None else fn(repo, prepared)
        elif write:
            with limits.writes():
                res = fn(repo)
        else:
            res = fn(repo)
    except nav.NavError as exc:
        return ms.nav_error_result(exc)
    except store.StoreLockedError as exc:
        return _locked(exc)
    return ms.tx_result(res) if write else ms.ok_result(res)


def _tx_overlay(repo: nav.Repo, tx_id: str | None) -> dict[str, bytes] | None:
    """Staged view of a transaction for a read tool; a dead transaction is a refusal."""
    if tx_id is None:
        return None
    try:
        return txn.read_overlay(repo, tx_id)
    except txstore.TxError as exc:
        raise nav.NavError(exc.code, str(exc), tx=tx_id) from exc


def _tx_reads(
    repo: nav.Repo, tx_id: str | None, *, paths: tuple[str, ...] = (), names: tuple[str, ...] = (),
) -> None:
    """Record what a read tool looked at in the transaction's read set (serializable only)."""
    if tx_id is None:
        return
    try:
        txn.record_reads(repo, tx_id, paths=paths, names=names)
    except txstore.TxError as exc:
        raise nav.NavError(exc.code, str(exc), tx=tx_id) from exc


def _committed_view(tx_id: str | None, res: Any) -> Any:
    """Graph-backed reads answer from the committed index: say so when a tx is in play."""
    if tx_id is None:
        return res
    return {"tx_view": "committed", "results": res}


def _clean(edit: dict[str, Any]) -> dict[str, Any]:
    """Drop None-valued keys so a staged edit carries only what the caller set."""
    return {k: v for k, v in edit.items() if v is not None}


def _stage(
    ctx: Context, root: str | None, tx_id: str, tool: str, edits: list[dict[str, Any]],
) -> CallToolResult:
    """Record edits into an open transaction; nothing touches disk."""
    return _run(ctx, root, lambda r: txn.stage(r, tx_id, tool, edits), write=True)


# --- repo & read tools -------------------------------------------------------


@server.tool(
    name="activate_repo", structured_output=False,
    description="Open a repository root (recover, index) and make it active for this session.",
)
def activate_repo(ctx: Context, path: str) -> CallToolResult:
    try:
        repo = ms.activate(ctx, path, nav.state_dir_default())
        with store.read_view(repo.store):
            payload: dict[str, Any] = {"repo": str(repo.root), **nav.status(repo)}
    except nav.NavError as exc:
        return ms.nav_error_result(exc)
    except store.StoreLockedError as exc:
        return _locked(exc)
    if repo.rebuilt:
        payload["rebuilt"] = repo.rebuilt
    return ms.ok_result(payload)


@server.tool(
    name="status", annotations=_READ_ONLY, structured_output=False,
    description="Index counts, stale files, installed packs and active roots.",
)
def status(ctx: Context, root: str | None = None) -> CallToolResult:
    try:
        repo, roots = ms.status_repo(ctx, root, nav.state_dir_default())
    except nav.NavError as exc:
        return ms.nav_error_result(exc)
    except store.StoreLockedError as exc:
        return _locked(exc)
    if repo is None:
        if root is not None:
            return ms.error_result("no_active_repo")
        empty = {"files": 0, "symbols": 0, "refs": 0, "unresolved": 0, "external": 0, "stale": []}
        return ms.ok_result(
            {**empty, **plugins.registry().status(), "surface": SURFACE, "repo": None, "roots": roots,
             "limits": limits.status()}
        )
    with store.read_view(repo.store):
        body = nav.status(repo)
    return ms.ok_result(
        {**body, "surface": SURFACE, "repo": str(repo.root), "roots": roots, "limits": limits.status()}
    )


@server.tool(
    name="outline", annotations=_READ_ONLY, structured_output=False,
    description="Bounded symbol headers of one file (no bodies), e.g. path 'pkg/mod.ext'.",
)
def outline(ctx: Context, path: str, root: str | None = None, tx: str | None = None) -> CallToolResult:
    def go(r: nav.Repo) -> dict[str, Any]:
        res = nav.outline(r, path, overlay=_tx_overlay(r, tx))
        _tx_reads(r, tx, paths=(res["path"],))
        return res
    return _run(ctx, root, go, read=True)


@server.tool(
    name="inspect", annotations=_READ_ONLY, structured_output=False,
    description="One symbol by name_path (e.g. 'Mod/func') with revision, signature, source and body.",
)
def inspect(
    ctx: Context, path: str, name_path: str | None = None, include_source: bool = True,
    include_body: bool = True, root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    def go(r: nav.Repo) -> dict[str, Any]:
        res = nav.inspect(
            r, path, name_path, include_source=include_source, include_body=include_body,
            overlay=_tx_overlay(r, tx),
        )
        _tx_reads(r, tx, paths=(res["path"],))
        return res
    return _run(ctx, root, go, read=True)


@server.tool(
    name="where", annotations=_READ_ONLY, structured_output=False,
    description="Find declarations by exact name_path or bare name.",
)
def where(ctx: Context, name: str, root: str | None = None, tx: str | None = None) -> CallToolResult:
    def go(r: nav.Repo) -> Any:
        _tx_reads(r, tx, names=(name,))
        return _committed_view(tx, nav.where(r, name))
    return _run(ctx, root, go, read=True)


@server.tool(
    name="uses", annotations=_READ_ONLY, structured_output=False,
    description="Every reference site of a symbol (callers, importers).",
)
def uses(ctx: Context, name_path: str, root: str | None = None, tx: str | None = None) -> CallToolResult:
    def go(r: nav.Repo) -> Any:
        _tx_reads(r, tx, names=(name_path,))
        return _committed_view(tx, nav.uses(r, name_path))
    return _run(ctx, root, go, read=True)


@server.tool(
    name="impact", annotations=_READ_ONLY, structured_output=False,
    description="Layered users-of-users blast radius of a symbol, up to depth.",
)
def impact(
    ctx: Context, name_path: str, depth: int = 3, root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    def go(r: nav.Repo) -> Any:
        _tx_reads(r, tx, names=(name_path,))
        return _committed_view(tx, nav.impact(r, name_path, depth=depth))
    return _run(ctx, root, go, read=True)


@server.tool(
    name="search", annotations=_READ_ONLY, structured_output=False,
    description="Ranked identifier search across the indexed repo.",
)
def search(ctx: Context, query: str, root: str | None = None, tx: str | None = None) -> CallToolResult:
    def go(r: nav.Repo) -> Any:
        _tx_reads(r, tx, names=(query,))
        return _committed_view(tx, nav.search(r, query))
    return _run(ctx, root, go, read=True)


@server.tool(
    name="trail", annotations=_READ_ONLY, structured_output=False,
    description=(
        "Ranked reading list for a task: the definitions where it lands and what they call, "
        "packed under a token budget. Call this first for any task."
    ),
)
def trail(
    ctx: Context, task: str, budget: int = 4000, files: list[str] | None = None,
    names: list[str] | None = None, root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    def prepare(r: nav.Repo) -> list[float] | None:
        # The embedder round-trip happens before limits.reads()/read_view.
        client = r.embed.client if r.embed is not None else None
        return trail_lib._query_vector(client, task)

    def go(r: nav.Repo, vector: list[float] | None) -> Any:
        res = trail_lib.trail(
            r, task, budget=budget, files=files, names=names,
            overlay=_tx_overlay(r, tx), vector=vector,
        )
        packed = tuple(dict.fromkeys(item["file"] for item in res["items"]))
        queried = tuple(dict.fromkeys([*(names or []), *trail_lib._identifiers(task)]))
        _tx_reads(r, tx, paths=packed, names=queried)
        return _committed_view(tx, res)
    return _run(ctx, root, go, read=True, prepare=prepare)


@server.tool(
    name="diagnostics", annotations=_READ_ONLY, structured_output=False,
    description="Parse errors plus unresolved/external references for one file.",
)
def diagnostics(ctx: Context, path: str, root: str | None = None, tx: str | None = None) -> CallToolResult:
    def go(r: nav.Repo) -> dict[str, Any]:
        res = nav.diagnostics(r, path, overlay=_tx_overlay(r, tx))
        _tx_reads(r, tx, paths=(res["path"],))
        return res
    return _run(ctx, root, go, read=True)


@server.tool(
    name="check", annotations=_READ_ONLY, structured_output=False,
    description="Run active packs' isolated container checks over a repo path (no active repo needed).",
)
def check(repo_path: str, files: list[str] | None = None) -> CallToolResult:
    return ms.ok_result(checks.check_repo(repo_path, files).as_dict())


@server.tool(
    name="reindex", structured_output=False,
    description="Re-scan the active repo and return refreshed status counts.",
)
def reindex(ctx: Context, root: str | None = None) -> CallToolResult:
    def go(r: nav.Repo) -> dict[str, Any]:
        indexer.index_repo(r.root, r.store)
        if r.embed is not None:
            r.embed.poke()
        return nav.status(r)

    return _run(ctx, root, go)


@server.tool(
    name="embedding_status", annotations=_READ_ONLY, structured_output=False,
    description="Embedding worker state and vector counts for the active repo.",
)
def embedding_status(ctx: Context, root: str | None = None) -> CallToolResult:
    def prepare(r: nav.Repo) -> dict[str, Any] | None:
        if r.embed is None:
            return None
        try:
            return {"ok": True, **r.embed.client.check()}
        except embedder.EmbeddingError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc)}

    def go(r: nav.Repo, health: dict[str, Any] | None) -> dict[str, Any]:
        _, expected, _ = embed_index.wanted(r.store, r.root)
        counts = vectors.counts(r.store, embedder.CONTRACT, expected=expected)
        if r.embed is None:
            return {"configured": False, "counts": counts}
        return {
            "configured": True, "url": r.embed.client.url, "model": r.embed.client.model,
            "contract": embedder.CONTRACT, "counts": counts, "worker": r.embed.state(),
            "health": health,
        }

    return _run(ctx, root, go, read=True, prepare=prepare)


# --- write & undo tools ------------------------------------------------------


@server.tool(
    name="create_file", structured_output=False,
    description="Create a new file; preview first (apply=false). Refuses existing files unless overwrite=true. With tx=..., stages into the transaction instead.",
)
def create_file(
    ctx: Context, path: str, content: str, overwrite: bool = False,
    revision: str | None = None, apply: bool = False,
    check: bool = False, root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    if tx is not None:
        edit = _clean({
            "op": "create_file", "path": path, "content": content,
            "overwrite": overwrite, "revision": revision,
        })
        return _stage(ctx, root, tx, "create_file", [edit])
    return _run(
        ctx, root,
        lambda r: tx_engine.create_file(
            r, path, content, overwrite=overwrite, revision=revision,
            apply=apply, check=check,
        ),
        write=True,
    )


@server.tool(
    name="replace_body", structured_output=False,
    description="Replace a symbol's body (or whole definition with include_signature=true) by name_path. With tx=..., stages into the transaction instead.",
)
def replace_body(
    ctx: Context, path: str, name_path: str, code: str, revision: str | None = None,
    include_signature: bool = False, indent: str | None = None, apply: bool = False,
    check: bool = False, root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    if tx is not None:
        edit = _clean({
            "op": "replace_body", "path": path, "name_path": name_path, "code": code,
            "include_signature": include_signature, "indent": indent, "revision": revision,
        })
        return _stage(ctx, root, tx, "replace_body", [edit])
    return _run(
        ctx, root,
        lambda r: tx_engine.replace_body(
            r, path, name_path, code, revision=revision, include_signature=include_signature,
            indent=indent, apply=apply, check=check,
        ),
        write=True,
    )


@server.tool(
    name="insert_adjacent", structured_output=False,
    description="Insert code before|after|first_in_body|last_in_body of a symbol by name_path. With tx=..., stages into the transaction instead.",
)
def insert_adjacent(
    ctx: Context, path: str, name_path: str, position: str, code: str,
    revision: str | None = None, apply: bool = False, check: bool = False,
    root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    if tx is not None:
        edit = _clean({
            "op": "insert_adjacent", "path": path, "name_path": name_path,
            "position": position, "code": code, "revision": revision,
        })
        return _stage(ctx, root, tx, "insert_adjacent", [edit])
    return _run(
        ctx, root,
        lambda r: tx_engine.insert_adjacent(
            r, path, name_path, position, code, revision=revision, apply=apply, check=check
        ),
        write=True,
    )


@server.tool(
    name="delete", structured_output=False,
    description="Delete a symbol by name_path; refuses live callers unless force=true. With tx=..., stages into the transaction instead.",
)
def delete(
    ctx: Context, path: str, name_path: str, revision: str | None = None,
    force: bool = False, apply: bool = False, check: bool = False, root: str | None = None,
    tx: str | None = None,
) -> CallToolResult:
    if tx is not None:
        edit = _clean({
            "op": "delete", "path": path, "name_path": name_path,
            "force": force, "revision": revision,
        })
        return _stage(ctx, root, tx, "delete", [edit])
    return _run(
        ctx, root,
        lambda r: tx_engine.delete(
            r, path, name_path, revision=revision, force=force, apply=apply, check=check
        ),
        write=True,
    )


@server.tool(
    name="text_edit", structured_output=False,
    description="Exact literal replacement in any text file; preview returns a revision to pin on apply. With tx=..., stages into the transaction instead.",
)
def text_edit(
    ctx: Context, path: str, find: str, replace: str, revision: str | None = None,
    replace_all: bool = False, apply: bool = False, check: bool = False,
    root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    if tx is not None:
        edit = _clean({
            "op": "text_edit", "path": path, "find": find, "replace": replace,
            "replace_all": replace_all, "revision": revision,
        })
        return _stage(ctx, root, tx, "text_edit", [edit])
    return _run(
        ctx, root,
        lambda r: tx_engine.text_edit(
            r, path, find, replace, revision=revision, replace_all=replace_all,
            apply=apply, check=check,
        ),
        write=True,
    )


@server.tool(
    name="apply_batch", structured_output=False,
    description="Apply several heterogeneous edits atomically under one batch_id (all or nothing). With tx=..., stages into the transaction instead.",
)
def apply_batch(
    ctx: Context, edits: list[dict[str, Any]], path: str | None = None,
    revision: str | None = None, apply: bool = False, check: bool = False,
    root: str | None = None, tx: str | None = None,
) -> CallToolResult:
    if tx is not None:
        defaults = _clean({"path": path, "revision": revision})
        staged = [_clean({**defaults, **edit}) for edit in edits]
        return _stage(ctx, root, tx, "apply_batch", staged)
    return _run(
        ctx, root,
        lambda r: tx_engine.apply_batch(r, edits, path=path, revision=revision, apply=apply, check=check),
        write=True,
    )


@server.tool(
    name="rename", structured_output=False,
    description="Graph-checked cross-file symbol rename; strict=true refuses uncertain scope. tx=... is refused (unsupported_in_tx) for now.",
)
def rename(
    ctx: Context, path: str, name_path: str, new_name: str, revision: str | None = None,
    strict: bool = True, apply: bool = False, check: bool = False, root: str | None = None,
    tx: str | None = None,
) -> CallToolResult:
    if tx is not None:
        refusal = tx_commit.error_envelope(
            "unsupported_in_tx", "rename cannot be staged yet; commit or abort the transaction first",
            tx=tx,
        )
        return _run(ctx, root, lambda r: refusal, write=True)

    def go(r: nav.Repo) -> dict[str, Any]:
        if apply:
            return rename_lib.apply_rename(r, path, name_path, new_name, revision, strict, check=check)
        return rename_lib.preview_rename(r, path, name_path, new_name, revision, strict)

    return _run(ctx, root, go, write=True)


@server.tool(
    name="begin_transaction", structured_output=False,
    description="Start an optimistic transaction (no lock taken); stage edits with tx=..., then commit_transaction. Returns tx, base_gen, expires_at.",
)
def begin_transaction(
    ctx: Context, isolation: str = "snapshot", label: str | None = None, root: str | None = None,
) -> CallToolResult:
    return _run(ctx, root, lambda r: txn.begin(r, isolation=isolation, label=label), write=True)


@server.tool(
    name="transaction_status", annotations=_READ_ONLY, structured_output=False,
    description="Staged ops, combined diff, validation and current conflicts of a tx.",
)
def transaction_status(ctx: Context, tx: str, root: str | None = None) -> CallToolResult:
    return _run(ctx, root, lambda r: txn.status(r, tx), write=True)


@server.tool(
    name="commit_transaction", structured_output=False,
    description="Validate and apply a transaction atomically as one undo batch; on conflict the tx stays open with the reasons. rebase=true replays its ops on the current state first (only when the conflict says rebaseable).",
)
def commit_transaction(
    ctx: Context, tx: str, check: bool = False, rebase: bool = False, root: str | None = None
) -> CallToolResult:
    return _run(
        ctx, root, lambda r: txn.commit(r, tx, check=check, rebase=rebase), write=True
    )


@server.tool(
    name="abort_transaction", structured_output=False,
    description="Discard a transaction's staged edits.",
)
def abort_transaction(ctx: Context, tx: str, root: str | None = None) -> CallToolResult:
    return _run(ctx, root, lambda r: txn.abort(r, tx), write=True)


def _undo_recorded(repo: nav.Repo, rels: frozenset[str], undo: Callable[[], Any]) -> Any:
    """Run an applied undo inside the committer section and record it in commit history.

    The undo is a commit like any other: recording it lets read-set checks see
    that the rels (and the names they define or reference) changed.
    """
    cm = committer.committer_for(repo.store)
    with cm.section():
        before = committer.names_for(repo.store, rels)
        res = undo()
        if res.ok:
            after = committer.names_for(repo.store, rels)
            cm.record(committer.CommitRecord(repo.store._gen, res.batch_id, rels, before | after))
            if repo.embed is not None:
                repo.embed.poke()
        return res


def _undo(repo: nav.Repo, path: str | None, batch_id: str | None, apply: bool) -> dict[str, Any]:
    j = repo.open_journal()
    try:
        if batch_id:
            # Validate journal-listed targets BEFORE any peek/undo reads their
            # bytes: a target that became an escaping symlink after the batch was
            # recorded must be refused, never read outside the active root.
            batch = journal.batch_paths(j, batch_id)
            if not batch:
                raise nav.NavError("unknown_target", f"unknown batch {batch_id!r}")
            targets = [str(paths.resolve_target(repo.root, p)[1]) for p in batch]
            res = journal.peek_batch(j, repo.root, batch_id)
            if res.ok and apply:
                rels = frozenset(batch)
                res = _undo_recorded(
                    repo, rels, lambda: journal.undo_batch(j, repo.root, batch_id, store=repo.store)
                )
        elif path:
            rel, target = paths.resolve_target(repo.root, path)
            targets = [str(target)]
            if apply:
                res = _undo_recorded(
                    repo, frozenset({rel}), lambda: journal.undo_last(j, repo.root, rel, store=repo.store)
                )
            else:
                res = journal.peek_last(j, repo.root, rel)
        else:
            raise nav.NavError("unknown_target", "undo needs path or batch_id")
    except paths.OutsideRepoError as exc:
        raise nav.NavError("outside_active_root", str(exc)) from exc
    finally:
        journal.close_journal(j)
    if not res.ok:
        raise nav.NavError(res.error_code or "unknown_target", res.error_code or "undo refused")
    out: dict[str, Any] = {
        "ok": True, "revision": res.revision, "error_code": None,
        "batch_id": res.batch_id, "created": res.created,
    }
    if apply:
        out["paths" if batch_id else "path"] = targets if batch_id else targets[0]
    return out


@server.tool(
    name="undo", structured_output=False,
    description="Preview (apply=false) or restore (apply=true) the last edit of a path or a whole batch_id.",
)
def undo(
    ctx: Context, path: str | None = None, batch_id: str | None = None,
    apply: bool = False, root: str | None = None,
) -> CallToolResult:
    return _run(ctx, root, lambda r: _undo(r, path, batch_id, apply))


def main(argv: list[str] | None = None) -> None:
    """Run Zhao MCP over stdio (default) or streamable-HTTP (--http)."""
    parser = argparse.ArgumentParser(
        prog="zhao-mcp", description="Zhao MCP server (stdio by default, or --http)"
    )
    parser.add_argument("--http", action="store_true", help="serve streamable-HTTP at /mcp")
    parser.add_argument(
        "--host", default=os.environ.get("ZHAO_HTTP_HOST") or _DEFAULT_HTTP_HOST,
        help="loopback host for --http (env ZHAO_HTTP_HOST)",
    )
    parser.add_argument(
        "--port", type=int,
        default=int(os.environ.get("ZHAO_HTTP_PORT") or _DEFAULT_HTTP_PORT),
        help="port for --http (env ZHAO_HTTP_PORT)",
    )
    args = parser.parse_args(argv)
    ms.set_transport_mode(http=args.http)
    if args.http:
        asyncio.run(server.run_streamable_http_async(host=args.host, port=args.port))
    else:
        asyncio.run(server.run_stdio_async())


__all__ = ["SURFACE", "main", "server"]

if __name__ == "__main__":
    main()
