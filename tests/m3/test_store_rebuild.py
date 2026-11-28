"""Issue #58: a LadybugDB storage-version mismatch or corrupted WAL must not
refuse activation.

The store is a rebuildable cache. activate_repo quarantines the unreadable
store (+ WAL), keeps the per-repo journal, creates a fresh store and reports
the rebuild (`Repo.rebuilt` / the MCP `rebuilt` payload field). A writer-version
marker in the store dir makes a future mismatch diagnosable.
"""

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
    calls = {"n": 0}

    def once(path):
        if calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError(_VERSION_ERROR)
        return real_open(path)

    monkeypatch.setattr(store_recovery, "open_graph", once)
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