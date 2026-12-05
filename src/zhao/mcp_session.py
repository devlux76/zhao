"""Per-connection active repo registry, wire envelopes and persisted roots (#94, #98).

The MCP server may serve several clients in one process, so the active repo
lives on the CONNECTION (the SDK's per-connection ``state`` dict), never in a
process global. Repos are shared by canonical root with a refcount: one store
never has two live Ladybug handles, yet two sessions can work on one repo; the
reads run on snapshots; writes serialize on the shared handle's
``store.writer_lock`` (an ``RLock``).

``activate`` atomically records each canonical root in
``<state_dir>/activated_roots.json`` so ephemeral stdio clients (one short-lived
process per call) can re-attach: a connection holding no root re-attaches the
unique persisted root, several persisted roots raise :class:`AmbiguousRootError`,
and ``--http`` never auto-attaches. This module never imports ``mcp_server``.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, TextContent

from zhao import indexer, journal, nav, paths, plugins, store
from zhao.plugins import PackRegistry

_ACTIVE_KEY = "zhao_active"
_HELD_KEY = "zhao_held"
_CLEANUP_KEY = "zhao_cleanup"
_ROOTS_FILE = "activated_roots.json"
_ROOTS_LOCK = "activated_roots.lock"
_LOCK = threading.RLock()
_GLOBAL_STATE: dict[str, Any] = {}  # fallback when the framework exposes no connection
_http_mode: bool = False

MESSAGES: dict[str, str] = {
    "no_active_repo": "no active repo: call activate_repo first (or pass root)",
    "ambiguous_root": "several repos are active; pass root to choose one",
    "outside_active_root": "path is outside the active repo root",
    "unknown_target": "no matching target",
    "stale_revision": "file changed since the pinned revision",
}


def set_transport_mode(*, http: bool) -> None:
    """Configure whether this process serves HTTP (strict) or stdio (re-attach)."""
    global _http_mode
    _http_mode = bool(http)


# --- wire envelopes ---------------------------------------------------------


def ok_result(payload: Any) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])


def error_result(
    code: str, message: str | None = None, *, validation: Any = None,
    check: Any = None, **extra: Any,
) -> CallToolResult:
    body: dict[str, Any] = {"code": code, "message": message or MESSAGES.get(code, code)}
    body.update({k: v for k, v in extra.items() if v is not None})
    payload: dict[str, Any] = {"error": body}
    if validation is not None:
        payload["validation"] = validation
    if check is not None:
        payload["check"] = check
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))], is_error=True
    )


def nav_error_result(exc: nav.NavError) -> CallToolResult:
    """Serialize a refusal; ``store_locked`` keeps the full lock detail (#84)."""
    payload = exc.as_error()
    if exc.code == "store_locked":
        payload["error"]["detail"] = exc.message
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))], is_error=True
    )


def tx_result(res: dict[str, Any]) -> CallToolResult:
    """Wrap a ``tx``/``rename`` dict; it carries ``error`` iff it refused."""
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(res))],
        is_error="error" in res,
    )


# --- shared repo registry ---------------------------------------------------


@dataclass
class _SharedRepo:
    repo: nav.Repo
    refs: int = 1


_shared: dict[str, _SharedRepo] = {}
# Roots whose last handle is being closed (outside _LOCK); set when the close finished.
_closing: dict[str, threading.Event] = {}


def _wait_closed(key: str) -> None:
    """Wait for an in-flight close of ``key`` to finish before (re)opening it.

    Call this WITHOUT ``_LOCK``: a close drains readers for up to 30 s, and holding
    the process-global registry lock that long would stall every session and every
    other root. The wait is bounded so a stuck close degrades to ``busy`` instead
    of wedging the server.
    """
    ev = _closing.get(key)
    if ev is not None and not ev.wait(store.read_wait_s()):
        raise nav.NavError(
            "busy", f"a close of {key!r} is still draining; retry shortly"
        )


def _shared_get(key: str) -> _SharedRepo | None:
    with _LOCK:
        return _shared.get(key)


def conn_state(ctx: Context) -> dict[str, Any]:
    """Per-connection scratch state; survives every request on the connection."""
    conn = getattr(getattr(ctx, "session", None), "_connection", None)
    return conn.state if conn is not None else _GLOBAL_STATE


class AmbiguousRootError(RuntimeError):
    """Several roots are active; the caller must pass ``root``."""

    def __init__(self, roots: list[str]) -> None:
        self.roots = list(roots)
        super().__init__(MESSAGES["ambiguous_root"])


def _roots_data(roots_path: Path) -> list[str]:
    try:
        data = json.loads(roots_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("roots"), list):
        return []
    return [r for r in data["roots"] if isinstance(r, str)]


def _live(raw: str, state_dir: Path) -> bool:
    p = Path(raw)
    return p.is_dir() and nav.store_path_for(p, state_dir).exists()


def _record_activated_root(key: str, state_dir: Path) -> None:
    """Persist an activated canonical root atomically (flock + ``os.replace``)."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    roots_path = state_dir / _ROOTS_FILE
    with (state_dir / _ROOTS_LOCK).open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        old = _roots_data(roots_path)
        roots = {r for r in old if _live(r, state_dir)}
        roots.add(key)
        if roots_path.is_file() and sorted(roots) == sorted(old):
            return
        tmp = state_dir / f".{_ROOTS_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps({"roots": sorted(roots)}) + "\n", encoding="utf-8")
        os.replace(tmp, roots_path)


def _persisted_roots(state_dir: Path | None) -> list[str]:
    """Sorted persisted roots that still exist and still have a store."""
    if state_dir is None:
        return []
    state_dir = Path(state_dir)
    roots_path = state_dir / _ROOTS_FILE
    if not roots_path.is_file():
        return []
    return sorted({r for r in _roots_data(roots_path) if _live(r, state_dir)})


def _bind_connection(ctx: Context, state: dict[str, Any], key: str) -> None:
    held = state.setdefault(_HELD_KEY, [])
    if key not in held:
        held.append(key)
    state[_ACTIVE_KEY] = key
    conn = getattr(getattr(ctx, "session", None), "_connection", None)
    if conn is not None and not state.get(_CLEANUP_KEY):
        state[_CLEANUP_KEY] = True
        conn.exit_stack.callback(_release_connection, state)


def _reattach(
    ctx: Context, key: str, state_dir: Path, *, pack_registry: PackRegistry | None = None
) -> nav.Repo:
    """Warm-open a persisted root: recover, and reindex only if rebuilt/stale langs."""
    state = conn_state(ctx)
    while True:
        _wait_closed(key)
        with _LOCK:
            entry = _shared.get(key)
            if entry is not None:
                if key not in (state.get(_HELD_KEY) or []):
                    entry.refs += 1
                    _bind_connection(ctx, state, key)
                state[_ACTIVE_KEY] = key
                return entry.repo
            if key in _closing:
                # A close began after our wait: release the registry lock, then wait it out.
                continue
            reg = plugins.registry() if pack_registry is None else pack_registry
            root = paths.canonical_root(key)
            store_path = nav.store_path_for(root, state_dir)
            try:
                graph, rebuilt = store.open_store(store_path, pack_registry=reg)
            except store.StoreLockedError as exc:
                raise nav.NavError(
                    "store_locked", str(exc), store_path=str(store_path)
                ) from exc
            graph.root = root
            journal_path = journal.repo_journal_path(store_path)
            try:
                recovered = journal.recover_on_activate(
                    journal_path, root, store=graph, pack_registry=reg
                )
                report = None
                if rebuilt or graph.needs_resolve_langs:
                    report = indexer.index_repo(root, graph, pack_registry=reg)
            except BaseException:
                store.close_store(graph)
                raise
            repo = nav.Repo(
                store=graph, root=root, store_path=store_path, journal_path=journal_path,
                rebuilt=rebuilt, recovered=recovered, index=report,
            )
            _shared[key] = _SharedRepo(repo)
            break
    _bind_connection(ctx, state, key)
    return repo


def get_active(
    ctx: Context, root: str | None = None, state_dir: Path | None = None,
    *, pack_registry: PackRegistry | None = None,
) -> nav.Repo | None:
    """Resolve the repo for a call; ``None`` means ``no_active_repo``."""
    state = conn_state(ctx)
    held = list(state.get(_HELD_KEY) or [])
    if root is not None:
        try:
            key = str(paths.canonical_root(root))
        except paths.OutsideRepoError:
            return None
        if key in held:
            entry = _shared_get(key)
            return entry.repo if entry is not None else None
        if state_dir is not None and key in _persisted_roots(state_dir):
            return _reattach(ctx, key, state_dir, pack_registry=pack_registry)
        return None
    if not held:
        if not _http_mode and state_dir is not None:
            persisted = _persisted_roots(state_dir)
            if len(persisted) == 1:
                return _reattach(ctx, persisted[0], state_dir, pack_registry=pack_registry)
            if len(persisted) > 1:
                raise AmbiguousRootError(persisted)
        return None
    if len(held) > 1:
        raise AmbiguousRootError(sorted(held))
    entry = _shared_get(held[0])
    return entry.repo if entry is not None else None


def active_roots(state_dir: Path | None = None) -> list[str]:
    """Every root active in this process (plus persisted stdio roots)."""
    with _LOCK:
        roots = set(_shared)
    if not _http_mode and state_dir is not None:
        roots.update(_persisted_roots(state_dir))
    return sorted(roots)


def current_active(
    ctx: Context, state_dir: Path | None = None, *, pack_registry: PackRegistry | None = None
) -> nav.Repo | None:
    """The most recently activated root on this connection (status display)."""
    key = conn_state(ctx).get(_ACTIVE_KEY)
    entry = _shared_get(key) if key is not None else None
    if entry is not None:
        return entry.repo
    if not _http_mode and state_dir is not None:
        persisted = _persisted_roots(state_dir)
        if len(persisted) == 1:
            return _reattach(ctx, persisted[0], state_dir, pack_registry=pack_registry)
    return None


def status_repo(
    ctx: Context, root: str | None = None, state_dir: Path | None = None,
    *, pack_registry: PackRegistry | None = None,
) -> tuple[nav.Repo | None, list[str]]:
    """Resolve the repo and active roots list for ``status``."""
    if root is not None:
        repo = get_active(ctx, root, state_dir, pack_registry=pack_registry)
    else:
        repo = current_active(ctx, state_dir, pack_registry=pack_registry)
    return repo, active_roots(state_dir)


def _release(key: str) -> None:
    """Drop one session's claim on a shared repo; close it at refcount zero."""
    with _LOCK:
        entry = _shared.get(key)
        if entry is None:
            return
        entry.refs -= 1
        if entry.refs > 0:
            return
        del _shared[key]
        done = _closing[key] = threading.Event()
    # Close outside the registry lock: draining readers can take seconds and must not stall
    # activate/get_active for every other session and root. A re-activation of this root
    # waits on ``done`` (see _wait_closed).
    try:
        entry.repo.close()
    finally:
        done.set()
        with _LOCK:
            if _closing.get(key) is done:
                del _closing[key]


def _release_connection(state: dict[str, Any]) -> None:
    """Connection teardown: release every root this connection held."""
    keys = list(state.pop(_HELD_KEY, None) or [])
    state.pop(_ACTIVE_KEY, None)
    state.pop(_CLEANUP_KEY, None)
    for key in keys:
        _release(key)


def deactivate(ctx: Context) -> None:
    _release_connection(conn_state(ctx))


def activate(
    ctx: Context, path: str, state_dir: Path | None = None,
    *, pack_registry: PackRegistry | None = None,
) -> nav.Repo:
    """Activate ``path`` for THIS connection (shared handle per canonical root).

    Earlier roots held by the connection stay reachable by explicit ``root``;
    unnamed calls with several held roots are refused as ``ambiguous_root``.
    """
    resolved_state = nav.state_dir_default(state_dir)
    try:
        root = paths.canonical_root(path)
    except paths.OutsideRepoError as exc:
        raise nav.NavError("outside_active_root", str(exc)) from exc
    key = str(root)
    state = conn_state(ctx)
    if key in (state.get(_HELD_KEY) or []):
        state[_ACTIVE_KEY] = key
        entry = _shared_get(key)
        if entry is not None:
            _record_activated_root(key, resolved_state)
            return entry.repo
    while True:
        _wait_closed(key)
        with _LOCK:
            entry = _shared.get(key)
            if entry is not None:
                entry.refs += 1
                repo = entry.repo
                break
            if key in _closing:
                # A close began after our wait: release the registry lock, then wait it out.
                continue
            repo = nav.activate_repo(
                root, state_dir=resolved_state, pack_registry=pack_registry
            )
            _shared[key] = _SharedRepo(repo)
            break
    _bind_connection(ctx, state, key)
    _record_activated_root(key, resolved_state)
    return repo


__all__ = [
    "AmbiguousRootError", "activate", "active_roots", "conn_state", "current_active",
    "deactivate", "error_result", "get_active", "nav_error_result", "ok_result",
    "set_transport_mode", "status_repo", "tx_result",
]
