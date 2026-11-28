"""Issue #58: a LadybugDB storage-version mismatch or corrupted WAL must not
refuse activation.

The store is a rebuildable cache. activate_repo quarantines the unreadable
store (+ WAL), keeps the per-repo journal, creates a fresh store and reports
the rebuild (`Repo.rebuilt` / the MCP `rebuilt` payload field). A writer-version
marker in the store dir makes a future mismatch diagnosable.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import ladybug
import pytest

from zhao import store_recovery
from m2.mcp_util import connected, ok, run
from m3.http_util import stdio_params
from zhao.indexer import index_repo
from zhao.journal import open_repo_journal, undo_last
from zhao.read import activate_repo, status
from zhao.write import apply_text_edit

SRC = b"def f():\n    return 1\n"
_VERSION_ERROR = (
    "Runtime exception: Trying to read a database file with a different "
    "version. Database file version: 53, Current build storage version: 49"
)


def _mk(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "a.py").write_bytes(SRC)
    return repo, tmp_path / "state"


def _close(r) -> None:
    r.graph.conn.close()
    r.graph.db.close()


def _store(r) -> Path:
    return Path(r.graph.db.database_path)


def _marker(store: Path) -> Path:
    return store.with_name(store.name + ".ladybug-version")


def _corrupt_wal(store: Path) -> None:
    store.with_name(store.name + ".wal").write_bytes(b"garbage")


@pytest.mark.parametrize(("marker_bytes", "previous_version"), [
    (b"0.23.0\n", "0.23.0"),
    (b"\xff", None),
])
def test_fake_newer_storage_version_is_quarantined_and_rebuilt(
    monkeypatch, tmp_path, marker_bytes, previous_version
):
    repo, state = _mk(tmp_path)
    r = activate_repo(repo, state_dir=state)
    index_repo(r.root, r.graph)
    store = _store(r)
    _close(r)
    _marker(store).write_bytes(marker_bytes)

    real_open = store_recovery.open_graph

    def still_incompatible(path):
        # The fake store stays unreadable while the original file is present;
        # the recheck under the recovery lock must see the same mismatch.
        if Path(path).exists():
            raise RuntimeError(_VERSION_ERROR)
        return real_open(path)

    monkeypatch.setattr(store_recovery, "open_graph", still_incompatible)
    r2 = activate_repo(repo, state_dir=state)
    try:
        assert r2.rebuilt is not None
        assert r2.rebuilt["reason"] == "storage_version_mismatch"
        assert r2.rebuilt["previous_version"] == previous_version
        assert any(".bad-" in p for p in r2.rebuilt["quarantined"])
        assert store.is_file()  # a fresh store was created
        assert _marker(store).read_text().strip() == ladybug.__version__
        index_repo(r2.root, r2.graph)  # the rebuilt store indexes normally
        assert status(r2)["files"] == 1
    finally:
        _close(r2)


def test_corrupted_wal_rebuilds_and_preserves_journal_undo(tmp_path):
    repo, state = _mk(tmp_path)
    r = activate_repo(repo, state_dir=state)
    index_repo(r.root, r.graph)
    store = _store(r)
    applied = apply_text_edit(r, "a.py", "return 1", "return 2")
    assert applied.applied is True
    _close(r)
    _corrupt_wal(store)

    r2 = activate_repo(repo, state_dir=state)
    try:
        assert r2.rebuilt is not None
        assert r2.rebuilt["reason"] == "corrupted_wal"
        assert any(".wal.bad-" in p for p in r2.rebuilt["quarantined"])
        assert _marker(store).read_text().strip() == ladybug.__version__

        # The per-repo journal survived the store rebuild, so undo still works.
        j = open_repo_journal(store)
        try:
            undone = undo_last(j, r2, "a.py")
        finally:
            j.conn.close()
        assert undone.ok is True
        assert (repo / "a.py").read_bytes() == SRC
    finally:
        _close(r2)


def test_activate_result_says_it_rebuilt(tmp_path):
    repo, state = _mk(tmp_path)
    r = activate_repo(repo, state_dir=state)
    index_repo(r.root, r.graph)
    store = _store(r)
    _close(r)
    _corrupt_wal(store)

    params = stdio_params(repo, state, tmp_path)

    async def body():
        async with connected(params) as (session, _):
            payload = await ok(session, "activate_repo", {"path": str(repo)})
            assert payload["files"] == 1
            assert payload["rebuilt"]["reason"] == "corrupted_wal"
            assert any(
                ".bad-" in p for p in payload["rebuilt"]["quarantined"]
            )

    run(body())


# --- concurrent recovery (Avery's PR #64 review race) ------------------------

# Process A: its open (under the per-store lock) sees an incompatible store, so
# it quarantines and rebuilds one, then HOLDS the fresh store open (as a live
# MCP server would).
_REBUILD_HOLDER = r"""
import json, sys, time
from pathlib import Path
from zhao import store_recovery

store, ready, release = map(Path, sys.argv[1:4])
real_open = store_recovery.open_graph

def incompatible(path):
    # Unreadable while the original store file exists; the fresh store does not.
    if Path(path).exists():
        raise RuntimeError(%(error)r)
    return real_open(path)

store_recovery.open_graph = incompatible
graph, rebuilt = store_recovery.open_store(store)
ready.write_text(json.dumps({"rebuilt": rebuilt is not None}))
deadline = time.monotonic() + 30
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
graph.conn.close()
graph.db.close()
"""

# An ordinary opener: the same production entry point every activation uses.
_OPENER = r"""
import json, sys
from pathlib import Path
from zhao import store_recovery

store, budget = Path(sys.argv[1]), float(sys.argv[2])
store_recovery._LOCK_WAIT_BUDGET = budget
try:
    graph, rebuilt = store_recovery.open_store(store)
except store_recovery.StoreLockedError:
    print(json.dumps({"error": "StoreLockedError"}))
else:
    print(json.dumps({"rebuilt": rebuilt is not None}))
    graph.conn.close()
    graph.db.close()
"""


def _wait_for(path: Path, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {path}")


def _run_opener(store, budget: float) -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", _OPENER, str(store), str(budget)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_second_activation_cannot_move_the_rebuilt_store(tmp_path):
    """Process A quarantines + rebuilds and holds the fresh store open; a second
    normal activation B must leave A's store in place (refusing store_locked)
    instead of renaming it, which would split them across indexes."""
    repo, state = _mk(tmp_path)
    r = activate_repo(repo, state_dir=state)
    index_repo(r.root, r.graph)
    store = _store(r)
    _close(r)

    ready = tmp_path / "ready"
    release = tmp_path / "release"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _REBUILD_HOLDER % {"error": _VERSION_ERROR},
            str(store),
            str(ready),
            str(release),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_for(ready)
        assert json.loads(ready.read_text()) == {"rebuilt": True}
        rebuilt_inode = store.stat().st_ino
        quarantined = sorted(
            p.name for p in store.parent.glob(store.name + ".bad-*")
        )
        assert quarantined  # A's rebuild did quarantine the old store

        second = _run_opener(store, 0.4)  # A holds the fresh store open
        # A still holds it, so B refuses; crucially B did not quarantine the
        # rebuilt store.
        assert second == {"error": "StoreLockedError"}
        assert store.is_file()
        assert store.stat().st_ino == rebuilt_inode  # the rebuilt store was not moved
        assert sorted(
            p.name for p in store.parent.glob(store.name + ".bad-*")
        ) == quarantined
    finally:
        release.write_text("go")
        try:
            holder_out = holder.communicate(timeout=40)[0]
        except subprocess.TimeoutExpired:
            holder.kill()
            holder_out = holder.communicate()[0]
    assert holder.returncode == 0, holder_out


def _seed_store(tmp_path):
    repo, state = _mk(tmp_path)
    r = activate_repo(repo, state_dir=state)
    index_repo(r.root, r.graph)
    store = _store(r)
    _close(r)
    return store


def test_normal_opener_cannot_enter_the_quarantine_window(tmp_path):
    """The parent holds the per-store lock with the original DB renamed aside,
    i.e. exactly the recovery window; a real subprocess doing a normal open
    must refuse and create nothing. After release it opens normally on retry."""
    store = _seed_store(tmp_path)
    with store_recovery._recovery_lock(store):
        for name in (store.name, store.name + ".wal"):
            src = store.with_name(name)
            if src.exists():
                src.rename(src.with_name(name + ".bad-inflight"))
        assert _run_opener(store, 0.3) == {"error": "StoreLockedError"}
        assert not store.exists()  # nothing recreated the DB inside the window
    # Lock released: the same ordinary opener proceeds.
    assert _run_opener(store, 5.0) == {"rebuilt": False}
    assert store.is_file()