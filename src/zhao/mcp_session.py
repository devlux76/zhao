"""Per-connection active repo registry (issue #57).

The MCP server may serve several clients in one process. The active repo must
therefore live on the CONNECTION, never in a process global: otherwise client
A's edit is resolved against client B's worktree.

The connection's ``state`` dict (documented by the MCP SDK as per-connection
scratch state that survives every request on that connection) holds the
activation. Repos are shared by canonical root with a refcount, preserving the
old invariant that one store never has two live Ladybug handles, while letting
two sessions work on the same repo.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from mcp.server.mcpserver import Context

from zhao import read
from zhao.indexer import index_repo
from zhao.journal import recover

_ACTIVE_KEY = "zhao_active"
_HELD_KEY = "zhao_held"
_CLEANUP_KEY = "zhao_cleanup"
_LOCK = threading.Lock()
_GLOBAL_STATE: dict = {}  # fallback when the framework exposes no connection


@dataclass
class _SharedRepo:
    repo: read.Repo
    refs: int = 1


_shared: dict[str, _SharedRepo] = {}


def conn_state(ctx: Context) -> dict:
    """Per-connection scratch state; survives every request on the connection."""
    conn = getattr(getattr(ctx, "session", None), "_connection", None)
    return conn.state if conn is not None else _GLOBAL_STATE


class AmbiguousRootError(RuntimeError):
    """This connection activated several roots; the caller must pass ``root``."""

    def __init__(self, roots: list[str]) -> None:
        self.roots = list(roots)
        super().__init__(
            "several repos are active on this connection; pass root to choose one"
        )


def get_active(ctx: Context, root: str | None = None) -> read.Repo | None:
    """The caller's repo, or a refusal signal.

    ``root`` names one of the roots this connection activated (explicit-root
    fallback). Without it, one held root is unambiguous; several held roots
    raise ``AmbiguousRootError`` instead of silently picking the last one.
    """
    state = conn_state(ctx)
    held = state.get(_HELD_KEY) or []
    if root is not None:
        key = str(Path(root).resolve())
        if key not in held:
            return None
        entry = _shared.get(key)
        return entry.repo if entry is not None else None
    if not held:
        return None
    if len(held) > 1:
        raise AmbiguousRootError(held)
    entry = _shared.get(held[0])
    return entry.repo if entry is not None else None


def active_roots() -> list[str]:
    """Every root currently activated in this server process (sorted)."""
    with _LOCK:
        return sorted(_shared)


def current_active(ctx: Context) -> read.Repo | None:
    """The most recently activated root on this connection (status display)."""
    key = conn_state(ctx).get(_ACTIVE_KEY)
    entry = _shared.get(key) if key is not None else None
    return entry.repo if entry is not None else None


def _close_repo(repo: read.Repo) -> None:
    g = repo.graph
    try:
        g.conn.close()
    finally:
        g.db.close()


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
    _close_repo(entry.repo)


def _release_connection(state: dict) -> None:
    """Connection teardown: release every root this connection held."""
    keys = list(state.pop(_HELD_KEY, None) or [])
    state.pop(_ACTIVE_KEY, None)
    for key in keys:
        _release(key)


def deactivate(ctx: Context) -> None:
    state = conn_state(ctx)
    _release_connection(state)


def activate(ctx: Context, path: str, state_dir: Path) -> read.Repo:
    """Activate ``path`` for THIS connection (shared handle per canonical root).

    Activation does NOT drop earlier roots held by the same connection: a
    caller that activated two roots keeps both reachable by explicit ``root``
    while unnamed calls are refused as ``ambiguous_root``.
    """
    root = Path(path).resolve()  # absolute: every echoed write path is absolute
    key = str(root)
    state = conn_state(ctx)
    conn = getattr(getattr(ctx, "session", None), "_connection", None)
    held = state.get(_HELD_KEY)
    if held is None:
        held = state[_HELD_KEY] = []
    if key in held:
        state[_ACTIVE_KEY] = key
        entry = _shared.get(key)
        if entry is not None:
            return entry.repo
    with _LOCK:
        entry = _shared.get(key)
        if entry is not None:
            entry.refs += 1
        else:
            repo = read.activate_repo(root, state_dir=state_dir)
            recover(repo)  # m3.md §3.6: reconcile interrupted writes BEFORE indexing
            index_repo(repo.root, repo.graph)
            entry = _SharedRepo(repo)
            _shared[key] = entry
        repo = entry.repo
    if key not in held:
        held.append(key)
    state[_ACTIVE_KEY] = key
    if conn is not None and not state.get(_CLEANUP_KEY):
        conn.exit_stack.callback(_release_connection, state)
        state[_CLEANUP_KEY] = True
    return repo