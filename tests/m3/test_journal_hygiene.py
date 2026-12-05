"""Regressions for bug c6d7f84: per-repo journal isolation + connection hygiene.

Contract (docs/specs/m3.md §3.5): the undo journal lives in a per-repo subdir
(not the shared repos/ level); two repos in ONE state dir with the same
relative path must not collide; one journal connection per active repo is
reused/closed (no per-apply leak); a pre-existing shared journal is quarantined
once (no data loss, never auto-assigned; bug aade73d) then the per-repo path is
used.

The isolation tests drive two real MCP servers (one active repo each) against
the SAME state dir — the exact collision scenario from the filed bug. The
connection test observes sqlite3.connect/close at the library boundary via a
monkeypatch proxy (no Ladybug handle is opened in the test for that case
beyond the single indexed fixture repo).

Flagged (simplest resolutions):
* Journal location scheme is NOT pinned (the store is a FILE at
  <state>/repos/<hash16>, so a same-name subdir is impossible). Tests observe
  undo behavior only, never a path literal.
* Migration observable (UPDATED bug aade73d / issue #7): a pre-existing shared
  entry is QUARANTINED (preserved verbatim, never auto-assigned), so per-repo
  undo is unknown_target and the repo's bytes are untouched. The shared-journal
  freeze guard asserts quarantine safety, not the old unsafe auto-assign.
* Connection observation = net still-open connections after N applies <= 1,
  which admits both "reuse one handle" and "close after apply".
"""

import hashlib
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import StdioServerParameters

from zhao.indexer import index_repo
from zhao.journal import open_journal, record
from zhao.read import activate_repo
from zhao.write import apply_replace_body
from m2.mcp_util import connected, err, ok, run

A_BYTES = b"def add(a, b):\n    return a + b\n"
B_BYTES = b"def add(a, b):\n    return a - b\n"
A_POST = "return a * b"
B_POST = "return a // b"
LEGACY_PRE = b"def add(a, b):\n    return a + b\n"
LEGACY_POST = b"def add(a, b):\n    return a % b\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mkrepo(root: Path, source: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "arith.py").write_bytes(source)
    return root


def _params(root: Path, state: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "zhao.mcp_server"],
        env={"ZHAO_STATE_DIR": str(state), "ZHAO_PYTHON_TARGET": "3.14"},
        cwd=str(root.parent),
    )


@pytest.fixture
def two_repo_env(tmp_path):
    state = tmp_path / "state"
    a = _mkrepo(tmp_path / "repo_a", A_BYTES)
    b = _mkrepo(tmp_path / "repo_b", B_BYTES)
    return SimpleNamespace(a=a, b=b, state=state, params_a=_params(a, state),
                           params_b=_params(b, state))


# --- per-repo isolation -------------------------------------------------------


def _apply(params, root, code):
    """One server lifecycle: activate + apply one edit."""
    async def body():
        async with connected(params) as (session, _):
            await ok(session, "activate_repo", {"path": str(root)})
            return await ok(session, "replace_body", {
                "path": "arith.py", "name_path": "add", "code": code, "apply": True,
            })
    return run(body())


def _undo(params, root, apply=True):
    """One server lifecycle: activate + undo (preview or apply)."""
    async def body():
        async with connected(params) as (session, _):
            await ok(session, "activate_repo", {"path": str(root)})
            return await ok(session, "undo", {"path": "arith.py", "apply": apply})
    return run(body())


def test_undo_in_repo_b_does_not_see_repo_a_history(two_repo_env):
    env = two_repo_env
    pre_b = (env.b / "arith.py").read_bytes()

    _apply(env.params_a, env.a, A_POST)  # only repo A has history

    async def body():
        async with connected(env.params_b) as (session, _):
            await ok(session, "activate_repo", {"path": str(env.b)})
            return await err(session, "undo", {"path": "arith.py", "apply": False})

    e = run(body())
    assert e["code"] == "unknown_target", e
    assert (env.b / "arith.py").read_bytes() == pre_b  # B untouched


def test_undo_in_both_repos_restores_each_own_preimage(two_repo_env):
    env = two_repo_env
    _apply(env.params_a, env.a, A_POST)
    _apply(env.params_b, env.b, B_POST)

    # Undo A FIRST (out of apply order) — the shared journal's LIFO lookup
    # would pick B's entry and refuse stale_revision.
    pa = _undo(env.params_a, env.a)
    assert pa["revision"] == _sha(A_BYTES)
    pb = _undo(env.params_b, env.b)
    assert pb["revision"] == _sha(B_BYTES)
    assert (env.a / "arith.py").read_bytes() == A_BYTES
    assert (env.b / "arith.py").read_bytes() == B_BYTES


# --- migration freeze guard ---------------------------------------------------


def test_legacy_journal_is_quarantined_not_auto_assigned(tmp_path):
    # Freeze-guard UPDATED for bug aade73d / issue #7 independent review: the
    # old auto-assign assumption (a legacy entry is undoable in the first
    # activating repo) is UNSAFE — a foreign entry passes the stale gate when
    # post-images match. Legacy entries are now QUARANTINED: preserved verbatim,
    # never auto-assigned, so per-repo undo is unknown_target and bytes are safe.
    root = _mkrepo(tmp_path / "repo", LEGACY_POST)
    state = tmp_path / "state"
    j = open_journal(state / "repos")  # the OLD shared location
    record(j, "legacy-batch", "arith.py", LEGACY_PRE, _sha(LEGACY_PRE),
           _sha(LEGACY_POST))
    j.conn.close()

    async def body():
        async with connected(_params(root, state)) as (session, _):
            await ok(session, "activate_repo", {"path": str(root)})
            # No auto-assign: the legacy entry is NOT undoable in this repo.
            e = await err(session, "undo", {"path": "arith.py", "apply": True})
            assert e["code"] == "unknown_target"

    run(body())
    # No corruption: the repo keeps its OWN bytes (the legacy pre_image is not
    # restored into it).
    assert (root / "arith.py").read_bytes() == LEGACY_POST
    # No data loss: the legacy entry survives in the quarantine artifact.
    q = state / "repos" / "journal.db.quarantine"
    assert q.is_file()
    con = sqlite3.connect(f"file:{q}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT batch_id, path, pre_image, pre_revision, post_revision "
            "FROM undo_entries"
        ).fetchall()
    finally:
        con.close()
    assert len(rows) == 1
    assert rows[0][0] == "legacy-batch"
    assert rows[0][2] == LEGACY_PRE
    assert rows[0][3] == _sha(LEGACY_PRE)
    # Shared journal consumed: never replayed.
    assert not (state / "repos" / "journal.db").exists()


# --- connection hygiene -------------------------------------------------------


class _TrackedConn:
    """Minimal proxy: delegates everything, records close()."""

    def __init__(self, conn, record_):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_rec", record_)

    def __getattr__(self, name):
        if name == "close":
            def close():
                self._rec["closed"] = True
                return self._conn.close()
            return close
        return getattr(self._conn, name)


@pytest.fixture
def lib_repo(tmp_path):
    root = _mkrepo(tmp_path / "repo", A_BYTES)
    r = activate_repo(root, state_dir=tmp_path / "state")
    index_repo(root, r.graph)
    yield r
    r.graph.conn.close()
    r.graph.db.close()


def test_repeated_applies_do_not_leak_journal_connections(lib_repo, monkeypatch):
    real_connect = sqlite3.connect
    opened: list[dict] = []

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        rec = {"closed": False}
        opened.append(rec)
        return _TrackedConn(conn, rec)

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)

    for i in range(4):
        res = apply_replace_body(lib_repo, "arith.py", "add", f"return {i + 1}")
        assert res.applied is True

    still_open = [rec for rec in opened if not rec["closed"]]
    assert len(still_open) <= 1, (
        f"journal sqlite connections leaked: {len(still_open)} of "
        f"{len(opened)} still open after 4 applies"
    )
