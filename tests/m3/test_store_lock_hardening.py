"""Regressions for bug 0c93f84: bounded store-lock wait + structured refusal.

Contract (docs/specs/m3.md §3.5): activate_repo waits / bounded-retries while
another process holds the Ladybug store lock, succeeds when the lock is
released inside the bound, and returns a structured ``store_locked`` refusal
on timeout. A clean (unlocked) activation still works.

SAFETY / HERMETICITY: the lock holder is ALWAYS a separate subprocess. The
test process never opens a Ladybug handle on the locked store (two handles
corrupt a store). Synchronisation is file-based with bounded polls; the only
timing knob is a short, documented hold window that guarantees the lock is
still held when activate is in flight. All waits bounded; no network.

Flagged (simplest resolution): the refusal observable is the established MCP
error envelope ``{"error": {"code": "store_locked", ...}}`` with isError=True
— the same shape every other tool refusal uses. A library-level exception
type is NOT pinned by these tests.
"""

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import StdioServerParameters

from glyphon.state import repo_store_dir
from m2.mcp_util import connected, ok, run

SAMPLE = b"def ping():\n    return 1\n"

# Self-contained holder: opens the Ladybug DB (acquiring its exclusive lock),
# signals readiness, waits for a release file, then closes the DB. Its own
# 30s deadline guarantees no orphan holds the lock if a test fails.
_HOLDER = r"""
import sys, time
from pathlib import Path
import ladybug
store, ready, release, done = map(Path, sys.argv[1:5])
store.parent.mkdir(parents=True, exist_ok=True)
db = ladybug.Database(store)
ready.write_text("ready")
deadline = time.monotonic() + 30
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
db.close()
done.write_text("done")
"""

# Deliberately small versus the spec's ~5s bound: proves a wait happened
# (current code fails the instant the lock is held) without a flaky long test.
HOLD_WINDOW = 0.6


@pytest.fixture
def lock_env(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "ping.py").write_bytes(SAMPLE)
    state = tmp_path / "state"
    sig = {n: tmp_path / n for n in ("ready", "release", "done")}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "glyphon.mcp_server"],
        env={"GLYPHON_STATE_DIR": str(state)},
        cwd=str(tmp_path),
    )
    # Pure computation — never opens a Ladybug handle in this process.
    store = repo_store_dir(root, state)
    return SimpleNamespace(root=root, state=state, store=store, sig=sig, params=params)


def _start_holder(env):
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(env.store), str(env.sig["ready"]),
         str(env.sig["release"]), str(env.sig["done"])],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if env.sig["ready"].is_file():
            return holder
        if holder.poll() is not None:
            out = holder.communicate()[0]
            raise AssertionError(f"lock holder exited before ready: {out}")
        time.sleep(0.01)
    holder.kill()
    raise AssertionError("lock holder never signalled ready")


def _wait_for(path: Path, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {path}")


def _release_holder(env, holder) -> None:
    env.sig["release"].write_text("go")  # idempotent (safe in finally)
    _wait_for(env.sig["done"])
    holder.communicate(timeout=5)


# --- clean control ------------------------------------------------------------


def test_activate_clean_control_without_lock(lock_env):
    async def body():
        async with connected(lock_env.params) as (session, _):
            payload = await ok(session, "activate_repo", {"path": str(lock_env.root)})
            assert payload["repo"] == str(lock_env.root)

    run(body())


# --- held past the bound -> structured refusal --------------------------------


def test_activate_held_past_bound_returns_store_locked(lock_env):
    holder = _start_holder(lock_env)
    try:
        async def body():
            async with connected(lock_env.params) as (session, _):
                res = await session.call_tool(
                    "activate_repo", {"path": str(lock_env.root)}
                )
                texts = [c.text for c in res.content if getattr(c, "type", None) == "text"]
                raw = texts[0] if texts else ""
                try:
                    payload = json.loads(raw)
                except (ValueError, TypeError):
                    payload = None
                assert res.is_error is True, f"expected refusal, got {raw!r}"
                assert isinstance(payload, dict), (
                    f"store_locked refusal was not a structured JSON envelope: {raw!r}"
                )
                assert payload.get("error", {}).get("code") == "store_locked", payload

        run(body())
    finally:
        _release_holder(lock_env, holder)


# --- released inside the bound -> waits and succeeds --------------------------


def test_activate_waits_for_release_then_succeeds(lock_env):
    holder = _start_holder(lock_env)
    try:
        async def body():
            async with connected(lock_env.params) as (session, _):
                task = asyncio.create_task(
                    session.call_tool("activate_repo", {"path": str(lock_env.root)})
                )
                # The task starts running at this await. Keep the lock held for
                # a short, bounded window so activate is genuinely in flight
                # when the release arrives (0.6s << the spec's ~5s bound).
                await asyncio.sleep(HOLD_WINDOW)
                lock_env.sig["release"].write_text("go")
                res = await task
                assert res.is_error is False, f"activate_repo failed: {res.content}"
                texts = [c.text for c in res.content if getattr(c, "type", None) == "text"]
                payload = json.loads(texts[0])
                assert payload["repo"] == str(lock_env.root)

        run(body())
    finally:
        _release_holder(lock_env, holder)
