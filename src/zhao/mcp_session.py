"""Per-connection active repo registry (issue #57).

The MCP server may serve several clients in one process. The active repo must
therefore live on the CONNECTION, never in a process global: otherwise client
A's edit is resolved against client B's worktree.

The connection's ``state`` dict (documented by the MCP SDK as per-connection
scratch state that survives every request on that connection) holds the
activation. Repos are shared by canonical root with a refcount, preserving the
old invariant that one store never has two live Ladybug handles, while letting
two sessions work on the same repo.

Concurrency: the SDK runs each sync tool call in its own worker thread, so
calls from many sessions arrive in parallel. Every tool call runs under one
``RLock`` per canonical repo root (``call_lock``), so calls on the same repo
are serialized end to end (revision check, write, journal, reindex) while
calls on different repos still run in parallel.

Sessionless MCP (protocol 2026-07-28+, e.g. OpenCode 2.x) has no connection
that outlives one request, so ``conn.state`` would forget the activation after
every call. Over HTTP, a request with no transport session is keyed instead on
the client's own session tag in ``_meta`` (any key whose last segment is
``sessionID``/``session_id``, e.g. ``ai.opencode/sessionID``). Those states live
in a bounded LRU map; evicting one only forgets it (over HTTP repo handles stay
warm anyway). A sessionless request without such a tag keeps per-request state:
pass ``root`` on every call.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from mcp.server.mcpserver import Context

from zhao import read
from zhao.indexer import index_repo
from zhao.journal import recover
from zhao.state import repo_store_dir
from zhao.store_recovery import mark_clean

_ACTIVE_KEY = "zhao_active"
_HELD_KEY = "zhao_held"
_CLEANUP_KEY = "zhao_cleanup"
_ROOTS_FILE = "activated_roots.json"
_ROOTS_LOCK = "activated_roots.lock"
_LOCK = threading.Lock()
_GLOBAL_STATE: dict = {}  # fallback when the framework exposes no connection
# Sessionless-HTTP client states keyed by the client's _meta session tag (LRU).
_CLIENT_STATES: OrderedDict[str, dict] = OrderedDict()
_CLIENT_STATES_MAX = 1024
_http_mode: bool = False


def set_transport_mode(*, http: bool) -> None:
    """Configure whether this process serves HTTP (strict) or stdio (re-attach)."""
    global _http_mode
    _http_mode = bool(http)


@dataclass
class _SharedRepo:
    repo: read.Repo
    refs: int = 1


_shared: dict[str, _SharedRepo] = {}

# One RLock per canonical root, never removed (a few bytes per root ever seen).
# Calls whose target cannot be determined up front take _UNKEYED; they can only
# end in a refusal (no_active_repo / ambiguous_root) and touch no repo.
_repo_locks: dict[str, threading.RLock] = {}
_UNKEYED = threading.RLock()


def repo_lock(key: str) -> threading.RLock:
    """The RLock serializing every tool call on canonical root ``key``."""
    with _LOCK:
        lock = _repo_locks.get(key)
        if lock is None:
            lock = _repo_locks[key] = threading.RLock()
        return lock


def call_lock_key(
    ctx: Context, root: str | None, state_dir: Path | None
) -> str | None:
    """The canonical root a repo-bound call will resolve to, without side effects.

    Mirrors ``get_active``: explicit ``root`` first, then this connection's one
    held root, then (stdio only) a unique persisted root. None means the call
    will be refused before touching any repo.
    """
    if root is not None:
        return str(Path(root).resolve())
    held = conn_state(ctx).get(_HELD_KEY) or []
    if len(held) == 1:
        return held[0]
    if not held and not _http_mode and state_dir is not None:
        persisted = _persisted_roots(state_dir)
        if len(persisted) == 1:
            return persisted[0]
    return None


def call_lock(key: str | None) -> threading.RLock:
    return repo_lock(key) if key is not None else _UNKEYED


def _client_session_key(ctx: Context) -> str | None:
    """The client's own session tag from this request's ``_meta``, or None."""
    try:
        meta = ctx.request_context.meta
    except (AttributeError, LookupError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    for k, v in meta.items():
        if (isinstance(k, str) and isinstance(v, str) and v
                and k.rsplit("/", 1)[-1].lower() in ("sessionid", "session_id")):
            return f"{k}={v}"
    return None


def conn_state(ctx: Context) -> dict:
    """Per-client scratch state; survives every request of that client.

    A transport session (stdio, legacy streamable HTTP) owns ``conn.state``.
    A sessionless HTTP request is keyed on its ``_meta`` session tag instead
    (module doc); such a state never registers connection cleanup."""
    conn = getattr(getattr(ctx, "session", None), "_connection", None)
    if _http_mode and getattr(conn, "session_id", None) is None:
        key = _client_session_key(ctx)
        if key is not None:
            with _LOCK:
                state = _CLIENT_STATES.pop(key, None)
                if state is None:
                    state = {_CLEANUP_KEY: True}  # no connection teardown to hook
                _CLIENT_STATES[key] = state
                while len(_CLIENT_STATES) > _CLIENT_STATES_MAX:
                    _CLIENT_STATES.popitem(last=False)
            return state
    return conn.state if conn is not None else _GLOBAL_STATE


class AmbiguousRootError(RuntimeError):
    """This connection activated several roots; the caller must pass ``root``."""

    def __init__(self, roots: list[str]) -> None:
        self.roots = list(roots)
        super().__init__(
            "several repos are active on this connection; pass root to choose one"
        )


def _record_activated_root(key: str, state_dir: Path) -> None:
    """Persist an activated canonical root under ``state_dir`` atomically."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / _ROOTS_LOCK
    roots_path = state_dir / _ROOTS_FILE
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        roots: set[str] = set()
        if roots_path.is_file():
            try:
                data = json.loads(roots_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("roots"), list):
                    roots.update(r for r in data["roots"] if isinstance(r, str))
            except (OSError, ValueError):
                pass
        if key not in roots:
            roots.add(key)
            tmp = state_dir / f".{_ROOTS_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
            tmp.write_text(json.dumps({"roots": sorted(roots)}) + "\n", encoding="utf-8")
            os.replace(tmp, roots_path)


def _persisted_roots(state_dir: Path | None) -> list[str]:
    """Return sorted existing persisted roots that still have a store in ``state_dir``."""
    if state_dir is None:
        return []
    state_dir = Path(state_dir)
    roots_path = state_dir / _ROOTS_FILE
    if not roots_path.is_file():
        return []
    try:
        data = json.loads(roots_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("roots"), list):
        return []
    valid: set[str] = set()
    for raw in data["roots"]:
        if not isinstance(raw, str):
            continue
        p = Path(raw)
        if p.is_dir() and repo_store_dir(p, state_dir).exists():
            valid.add(str(p))
    return sorted(valid)


def _bind_connection(ctx: Context, state: dict, key: str) -> None:
    """Attach ``key`` to ``state`` and register connection cleanup once."""
    held = state.get(_HELD_KEY)
    if held is None:
        held = state[_HELD_KEY] = []
    if key not in held:
        held.append(key)
    state[_ACTIVE_KEY] = key
    conn = getattr(getattr(ctx, "session", None), "_connection", None)
    if conn is not None and not state.get(_CLEANUP_KEY):
        conn.exit_stack.callback(_release_connection, state)
        state[_CLEANUP_KEY] = True


def _reattach(ctx: Context, key: str, state_dir: Path) -> read.Repo:
    """Re-open a persisted repo handle for this connection without forcing a cold reindex."""
    state = conn_state(ctx)
    held = state.get(_HELD_KEY) or []
    with _LOCK:
        entry = _shared.get(key)
        if entry is not None:
            if key not in held:
                entry.refs += 1
        else:
            repo = read.activate_repo(Path(key), state_dir=state_dir)
            recover(repo)
            if repo.rebuilt:
                index_repo(repo.root, repo.graph)
            entry = _SharedRepo(repo)
            _shared[key] = entry
        repo = entry.repo
    _bind_connection(ctx, state, key)
    return repo


def get_active(
    ctx: Context, root: str | None = None, state_dir: Path | None = None
) -> read.Repo | None:
    """The caller's repo, or a refusal signal.

    ``root`` names one of the roots this connection activated (or persisted in
    ``state_dir``). Without ``root``, one held root is unambiguous; several held
    roots raise ``AmbiguousRootError``. Over stdio (never ``--http``), an
    ephemeral process with no held roots falls back to a unique persisted root
    in ``state_dir`` or raises ``AmbiguousRootError`` if several exist.
    """
    state = conn_state(ctx)
    held = state.get(_HELD_KEY) or []
    if root is not None:
        key = str(Path(root).resolve())
        if key in held:
            entry = _shared.get(key)
            return entry.repo if entry is not None else None
        if state_dir is not None and key in _persisted_roots(state_dir):
            return _reattach(ctx, key, state_dir)
        return None
    if not held:
        if not _http_mode and state_dir is not None:
            persisted = _persisted_roots(state_dir)
            if len(persisted) == 1:
                return _reattach(ctx, persisted[0], state_dir)
            if len(persisted) > 1:
                raise AmbiguousRootError(persisted)
        return None
    if len(held) > 1:
        raise AmbiguousRootError(sorted(held))
    entry = _shared.get(held[0])
    return entry.repo if entry is not None else None


def active_roots(state_dir: Path | None = None, ctx: Context | None = None) -> list[str]:
    """Roots visible to the caller: over HTTP only the roots THIS connection
    activated (other agents' repos are not its business); over stdio every
    root of the process plus the persisted ones."""
    if _http_mode and ctx is not None:
        return held_roots(ctx)
    with _LOCK:
        roots = set(_shared)
    if not _http_mode and state_dir is not None:
        roots.update(_persisted_roots(state_dir))
    return sorted(roots)


def current_active(ctx: Context, state_dir: Path | None = None) -> read.Repo | None:
    """The most recently activated root on this connection (status display)."""
    key = conn_state(ctx).get(_ACTIVE_KEY)
    entry = _shared.get(key) if key is not None else None
    if entry is not None:
        return entry.repo
    if not _http_mode and state_dir is not None:
        persisted = _persisted_roots(state_dir)
        if len(persisted) == 1:
            return _reattach(ctx, persisted[0], state_dir)
    return None


def status_repo(
    ctx: Context, root: str | None = None, state_dir: Path | None = None
) -> tuple[read.Repo | None, list[str]]:
    """Resolve the repo and active roots list for ``status``."""
    # status is the discovery call: it never refuses. With several roots it
    # reports the most recently activated one; roots lists all of THIS
    # connection's roots (#172), never other connections'.
    repo = get_active(ctx, root, state_dir) if root is not None else current_active(ctx, state_dir)
    return repo, active_roots(state_dir, ctx)


def _close_repo(repo: read.Repo) -> None:
    g = repo.graph
    store = g.db.database_path
    try:
        g.conn.close()
    finally:
        g.db.close()
        mark_clean(store)


def _release(key: str) -> None:
    """Drop one session's claim on a shared repo; close it at refcount zero.

    Runs under the repo's call lock (taken before ``_LOCK``, the same order as
    tool calls) so a handle is never closed under an in-flight call, and a
    re-activation of the same root waits until the old handle is closed.
    """
    with repo_lock(key):
        with _LOCK:
            entry = _shared.get(key)
            if entry is None:
                return
            entry.refs -= 1
            if entry.refs > 0 or _http_mode:
                return  # HTTP: keep the handle warm for the next session
            del _shared[key]
        _close_repo(entry.repo)


def _release_connection(state: dict) -> None:
    """Connection teardown: release every root this connection held."""
    keys = list(state.pop(_HELD_KEY, None) or [])
    state.pop(_ACTIVE_KEY, None)
    for key in keys:
        _release(key)


class InvalidRootError(ValueError):
    """activate_repo path is relative, empty, missing or not a directory."""


class OverlappingRootError(RuntimeError):
    """The new root contains, or is inside, a root this connection holds."""

    def __init__(self, key: str, roots: list[str]) -> None:
        self.key, self.roots = key, sorted(roots)
        super().__init__(f"{key} overlaps held root(s) {', '.join(self.roots)}")


def _inside(child: str, parent: str) -> bool:
    return child.startswith(parent.rstrip("/") + "/")


def validate_root_path(path: str) -> Path:
    """Absolute, existing directory, resolved (symlinks followed)."""
    raw = (path or "").strip()
    if not raw or not Path(raw).expanduser().is_absolute():
        raise InvalidRootError(
            f"path must be an absolute directory path, got {path!r} (relative paths "
            "would resolve against the server's own working directory)")
    root = Path(raw).expanduser().resolve()
    if not root.exists():
        raise InvalidRootError(f"{root} does not exist")
    if not root.is_dir():
        raise InvalidRootError(f"{root} is not a directory; pass the repository root")
    return root


def held_roots(ctx: Context) -> list[str]:
    return sorted(conn_state(ctx).get(_HELD_KEY) or [])


def deactivate(ctx: Context) -> None:
    state = conn_state(ctx)
    _release_connection(state)


def activate(ctx: Context, path: str, state_dir: Path) -> read.Repo:
    """Activate ``path`` for THIS connection (shared handle per canonical root).

    Activation does NOT drop earlier roots held by the same connection: a
    caller that activated two roots keeps both reachable by explicit ``root``
    while unnamed calls are refused as ``ambiguous_root``.
    """
    root = validate_root_path(path)  # absolute: every echoed write path is absolute
    key = str(root)
    state = conn_state(ctx)
    held = state.get(_HELD_KEY) or []
    if key in held:
        state[_ACTIVE_KEY] = key
        entry = _shared.get(key)
        if entry is not None:
            _record_activated_root(key, state_dir)
            return entry.repo
    overlap = [h for h in held if h != key and (_inside(key, h) or _inside(h, key))]
    if overlap:
        raise OverlappingRootError(key, overlap)
    # The caller holds this root's call lock (mcp_server), so the expensive
    # open + index runs OUTSIDE the process-wide _LOCK: other repos/worktrees
    # keep working in parallel while this one indexes.
    with _LOCK:
        entry = _shared.get(key)
        if entry is not None:
            entry.refs += 1
    if entry is None:
        repo = read.activate_repo(root, state_dir=state_dir)
        recover(repo)  # m3.md §3.6: reconcile interrupted writes BEFORE indexing
        index_repo(repo.root, repo.graph)
        with _LOCK:
            entry = _shared[key] = _SharedRepo(repo)
    else:
        index_repo(entry.repo.root, entry.repo.graph)  # warm handle: pick up disk changes
    repo = entry.repo
    _bind_connection(ctx, state, key)
    _record_activated_root(key, state_dir)
    return repo