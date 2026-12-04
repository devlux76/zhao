"""Swarm safety layer: one wrapper around EVERY MCP tool call (v1 usage audit).

Many agents share one HTTP server. Each sync tool call runs in its own worker
thread, so the wrapper:

1. serializes calls per canonical repo root (``mcp_session.call_lock``) —
   different repos/worktrees still run in parallel;
2. reconciles the index with disk before the call (an external edit, a new
   untracked file or a deleted file is re-indexed, ~10 ms when nothing
   changed), so agents never see ``stale_revision`` merely because someone
   used a native editor;
3. keeps per-session optimistic-concurrency pins: reading a symbol
   (``inspect``/``outline``) or previewing an edit records its
   ``symbol_revision``; a later ``apply=true`` without an explicit
   ``revision`` is pinned to it automatically, so a concurrent change to that
   symbol refuses with ``stale_revision`` instead of being overwritten
   ("preview is a promise"). Edits elsewhere in the file never conflict;
4. records which journal batches this session applied, so ``undo {path}``
   only ever reverts the caller's own latest edit (``not_owner`` otherwise)
   and never one file of a multi-file batch (``batch_member``);
5. accepts Python ``Class.method`` for ``Class/method``;
6. turns any unexpected exception into a structured ``internal_error``.
"""

from __future__ import annotations

import functools
import inspect as _inspect
import json
import logging
from collections import Counter
from pathlib import Path

from mcp_types import CallToolResult

from zhao import read
from zhao import mcp_session as ms
from zhao.edit_guard import symbol_revision
from zhao.graph import _rows
from zhao.indexer import _walk_stats, index_repo, stale_files
from zhao.journal import open_repo_journal
from zhao.packs import CALL_REF_KIND
from zhao.paths import OutsideRepoError, resolve_target

_PATH_ARG = {"activate_repo": "path", "check": "repo_path"}
_PIN_TOOLS = ("replace_body", "delete", "insert_adjacent")
_FILE_WRITES = _PIN_TOOLS + ("text_edit", "apply_batch", "undo", "create_file")
_NAME_TOOLS = {"where": "name", "uses": "name_path", "impact": "name_path"}
_PINS, _OWNED = "zhao_pins", "zhao_owned"
_OWNED_MAX = 500


# --- helpers -----------------------------------------------------------------


def _payload(res) -> object | None:
    if not isinstance(res, CallToolResult) or res.is_error or not res.content:
        return None
    try:
        return json.loads(res.content[0].text)
    except (AttributeError, ValueError):
        return None


def _rel(repo, path) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    try:
        return resolve_target(repo.root, path)[0]
    except (OutsideRepoError, OSError, ValueError):
        return None


def _shared_repo(key: str | None):
    entry = ms._shared.get(key) if key is not None else None
    return entry.repo if entry is not None else None


def reconcile(repo) -> None:
    """Re-index when disk and index disagree (edited, added or removed files)."""
    g = repo.graph
    stored = {p for (p,) in _rows(g, "MATCH (f:File) RETURN f.path")}
    on_disk = {rel for rel, _m, _s in _walk_stats(repo.root)}
    if on_disk != stored or stale_files(repo.root, g):
        index_repo(repo.root, g)


def _symrevs(repo, rel: str) -> dict[str, str]:
    """name_path -> symbol_revision for one file (current disk == index)."""
    try:
        source = (repo.root / rel).read_bytes()
    except OSError:
        return {}
    _rev, syms = read.indexed_outline(repo, rel)
    out: dict[str, str] = {}
    for s in syms:
        out.setdefault(s["name_path"], symbol_revision(source, s))
    return out


def _state(ctx) -> dict | None:
    return ms.conn_state(ctx) if ctx is not None else None


def owned_batches(ctx) -> list[str]:
    st = _state(ctx)
    return list(st.get(_OWNED, [])) if st is not None else []


def _newest_batch(repo, rel: str) -> tuple[str | None, int]:
    j = open_repo_journal(Path(repo.graph.db.database_path))
    try:
        row = j.conn.execute(
            "SELECT batch_id FROM undo_entries WHERE path = ? ORDER BY id DESC LIMIT 1",
            (rel,),
        ).fetchone()
        if row is None:
            return None, 0
        n = j.conn.execute(
            "SELECT COUNT(DISTINCT path) FROM undo_entries WHERE batch_id = ?", (row[0],)
        ).fetchone()[0]
        return row[0], n
    finally:
        j.conn.close()


def _unresolved(repo) -> Counter:
    """(file, target_name, in_symbol) -> count of plain calls nothing defines."""
    rows = _rows(
        repo.graph,
        "MATCH (r:Ref) WHERE r.resolved = false AND r.kind = $call "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN r.file, r.target_name, enc.name_path",
        {"call": CALL_REF_KIND},
    )
    return Counter((f, t, s) for f, t, s in rows)


# --- before / after hooks ----------------------------------------------------


def _before(name: str, ctx, key, repo, a: dict, err):
    st = _state(ctx)
    path = a.get("path")
    np = a.get("name_path")
    # Python names never contain dots: `Class.method` means `Class/method`.
    if isinstance(np, str) and "." in np and "/" not in np and str(path or "").endswith(".py"):
        a["name_path"] = np = np.replace(".", "/")
    rel = _rel(repo, path)
    if name in _PIN_TOOLS and a.get("apply") and a.get("revision") is None and rel and st:
        pin = st.get(_PINS, {}).get((key, rel, np))
        if pin is not None:
            a["revision"] = pin  # implicit optimistic-concurrency pin
    if name == "undo" and a.get("apply") and rel and not a.get("batch_id"):
        bid, nfiles = _newest_batch(repo, rel)
        if bid is not None and nfiles > 1:
            return err("batch_member", detail=(
                f"the newest edit to {rel} is part of batch {bid}, which changed "
                f"{nfiles} files (e.g. a rename); undo it as a whole with batch_id={bid}"))
        if bid is not None and ms._http_mode and st is not None and bid not in st.get(_OWNED, []):
            return err("not_owner", detail=(
                f"the newest edit to {rel} (batch {bid}) was made by another session; "
                "undo {path} only reverts your own latest edit. Undo your edit with "
                "the batch_id its apply returned (status.my_batches lists them)"))
    if a.get("apply") and (name in _FILE_WRITES or name == "rename"):
        return {"rel": rel, "pre": _symrevs(repo, rel) if rel else {}, "unres": _unresolved(repo)}
    return None


def _after(name: str, ctx, key, repo, a: dict, res, snap):
    st = _state(ctx)
    payload = _payload(res)
    if st is None or payload is None:
        return res
    pins: dict = st.setdefault(_PINS, {})
    rel = _rel(repo, a.get("path"))
    if name == "inspect" and isinstance(payload, dict) and rel:
        try:
            source = (repo.root / rel).read_bytes()
        except OSError:
            return res
        payload["symbol_revision"] = symbol_revision(source, payload)
        # The code itself: agents must not need a native Read to see what they edit.
        payload["source"] = source[payload["start_byte"] : payload["end_byte"]].decode("utf-8", "replace")
        pins[(key, rel, payload["name_path"])] = payload["symbol_revision"]
        return _rewrap(res, payload)
    if name == "outline" and isinstance(payload, dict) and rel:
        revs = _symrevs(repo, rel)
        for s in payload.get("symbols", []):
            s["symbol_revision"] = revs.get(s["name_path"])
            pins[(key, rel, s["name_path"])] = s["symbol_revision"]
        return _rewrap(res, payload)
    if name in _PIN_TOOLS and not a.get("apply") and rel and payload.get("ok"):
        rev = _symrevs(repo, rel).get(a.get("name_path"))
        if rev is not None:
            pins[(key, rel, a["name_path"])] = rev  # the preview is a promise
        return res
    if not a.get("apply") or not isinstance(payload, dict) or snap is None:
        return res
    bid = payload.get("batch_id")
    if bid:
        owned = st.setdefault(_OWNED, [])
        owned.append(bid)
        del owned[:-_OWNED_MAX]
    if name == "rename":
        for k in [k for k in pins if k[0] == key]:
            del pins[k]  # sites moved across files: re-read before relying on pins
    elif snap["rel"] is not None:
        post = _symrevs(repo, snap["rel"])
        for k in [k for k in pins if k[0] == key and k[1] == snap["rel"]]:
            if pins[k] == snap["pre"].get(k[2]):  # still what we last saw: follow our own write
                if k[2] in post:
                    pins[k] = post[k[2]]
                else:
                    del pins[k]
        if name in _PIN_TOOLS and a.get("name_path") in post:
            pins[(key, snap["rel"], a["name_path"])] = post[a["name_path"]]
    new = _unresolved(repo) - snap["unres"]
    if not new:
        return res
    # #163: a write (text_edit rename, delete, undo ...) that leaves calls
    # pointing at nothing says so instead of reporting a clean success.
    payload["new_unresolved"] = [
        {"file": f, "target_name": t, "in_symbol": s, "count": n}
        for (f, t, s), n in sorted(new.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or ""))
    ][:50]
    return _rewrap(res, payload)


def _rewrap(res: CallToolResult, payload) -> CallToolResult:
    return CallToolResult(
        content=[type(res.content[0])(type="text", text=json.dumps(payload))],
        is_error=res.is_error,
    )


def _empty(res) -> bool:
    payload = _payload(res)
    return payload == [] if payload is not None else False


# --- the wrapper -------------------------------------------------------------


def serialized(name: str, fn, *, state_dir, err):
    """Wrap one tool: per-repo lock, reconcile, pins, ownership, structured errors."""
    if _inspect.iscoroutinefunction(fn):  # every Zhao tool is sync; keep it so
        raise TypeError(f"tool {name} must be sync to be serialized")
    sig = _inspect.signature(fn)
    path_arg = _PATH_ARG.get(name)

    @functools.wraps(fn)
    def call(*args, **kwargs):
        try:
            bound = sig.bind_partial(*args, **kwargs)
            a = bound.arguments
            ctx = a.get("ctx")
            if path_arg is not None:
                raw = a.get(path_arg)
                key = str(Path(raw).expanduser().resolve()) if isinstance(raw, str) and raw.strip() else None
            else:
                key = ms.call_lock_key(ctx, a.get("root"), state_dir())
            with ms.call_lock(key):
                repo = _shared_repo(key)
                snap = None
                if repo is not None and name not in ("activate_repo", "check"):
                    reconcile(repo)
                    refusal = _before(name, ctx, key, repo, a, err)
                    if isinstance(refusal, CallToolResult):
                        return refusal
                    snap = refusal
                res = fn(*bound.args, **bound.kwargs)
                arg = _NAME_TOOLS.get(name)
                if arg and isinstance(a.get(arg), str) and "." in a[arg] and "/" not in a[arg] and _empty(res):
                    a[arg] = a[arg].replace(".", "/")  # Class.method -> Class/method
                    res = fn(*bound.args, **bound.kwargs)
                if repo is None:
                    repo = _shared_repo(key)
                if repo is not None:
                    res = _after(name, ctx, key, repo, a, res, snap)
                return res
        except Exception as exc:  # noqa: BLE001 — never an opaque "Error executing tool"
            logging.getLogger("zhao.mcp").exception("tool %s failed", name)
            return err("internal_error", detail=f"{type(exc).__name__}: {exc}"[:500])

    return call
