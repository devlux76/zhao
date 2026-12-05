"""Regression tests for the PR #202 review: name read sets, pool/limit waits, store close,
retained-bytes fallback, transaction_status dispatch, env parsing, unreadable staged paths."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from tests.core.test_mcp_and_cli import _isolated, ctxs, mkrepo, ok, refused  # noqa: F401
from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import limits, nav, plugins, store, tx, txn
from zhao import mcp_server as S
from zhao.plugins import PackRegistry

A_SRC = "def foo():\n    return 1\n\ndef bar():\n    return 2\n"
B_SRC = "def baz():\n    return 3\n"


@pytest.fixture(autouse=True)
def _fresh_limits():
    limits.reset()
    yield
    limits.reset()


# --- 1. qualified name reads must collide with leaf-named commit records ------------------


@pytest.mark.parametrize("browsed", ["foo", "Mod/foo", "pkg.mod.foo"])
def test_serializable_qualified_name_read_conflicts(tmp_path: Path, browsed: str):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC, "b.demo": B_SRC}, reg)
    try:
        t = txn.begin(repo, isolation="serializable")["tx"]
        txn.record_reads(repo, t, names=(browsed,))
        staged = txn.stage(repo, t, "replace_body", [
            {"op": "replace_body", "path": "b.demo", "name_path": "baz", "code": "return 30"},
        ], pack_registry=reg)
        assert staged["ok"] is True
        outside = tx.text_edit(repo, "a.demo", "return 1", "return 9", apply=True, pack_registry=reg)
        assert outside["applied"] is True

        res = txn.commit(repo, t, pack_registry=reg)
        assert res["error"]["code"] == "tx_conflict", res
        assert any(c["kind"] == "read" and "foo" in c.get("names", ()) for c in res["conflicts"])
    finally:
        repo.close()


# --- 2. close never closes the database under a running reader ----------------------------


def test_reader_pool_timed_out_drain_defers_close(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    pool = repo.store.readers
    conn = pool.get()
    called = []
    try:
        assert pool.close(drain_s=0.05, on_drained=lambda: called.append(1)) is False
        assert called == []
        conn.execute("RETURN 1")  # the database is still open for the straggler
    finally:
        pool.put(conn)
    assert called == [1]
    repo.store.readers = None  # pool already closed; let close_store finish the rest
    repo.close()


def test_release_closes_repo_outside_registry_lock(tmp_path: Path, ctxs, monkeypatch):
    from zhao import mcp_session as ms

    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    root = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    c = ctxs()
    ok(S.activate_repo(c, str(root)))
    held = []
    real_close = nav.Repo.close

    def spy(self):
        held.append(ms._LOCK.locked())
        real_close(self)

    monkeypatch.setattr(nav.Repo, "close", spy)
    ms.deactivate(c)
    assert held == [False]


def test_activate_waits_for_close_outside_registry_lock(tmp_path, ctxs, monkeypatch):
    from zhao import mcp_session as ms

    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    root = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    c = ctxs()
    seen: list[bool] = []
    real = ms._wait_closed

    def spy(key):
        seen.append(ms._LOCK.locked())
        real(key)

    monkeypatch.setattr(ms, "_wait_closed", spy)
    ok(S.activate_repo(c, str(root)))
    assert seen and all(not locked for locked in seen)


def test_wait_closed_times_out_busy(monkeypatch):
    from zhao import mcp_session as ms

    monkeypatch.setattr(store, "read_wait_s", lambda: 0.01)
    ev = threading.Event()
    ms._closing["/stuck-root"] = ev
    try:
        with pytest.raises(nav.NavError) as excinfo:
            ms._wait_closed("/stuck-root")
        assert excinfo.value.code == "busy"
    finally:
        ms._closing.pop("/stuck-root", None)


# --- 3. the writer never waits on the reader pool; the pool wait is bounded --------------


def test_rows_under_writer_lock_do_not_use_reader_pool(tmp_path: Path, monkeypatch):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    try:
        def boom(*a, **k):
            raise AssertionError("writer waited on the reader pool")

        monkeypatch.setattr(repo.store.readers, "get", boom)
        with repo.store.writer_lock:
            got = store.rows(repo.store, "MATCH (s:Symbol) RETURN s.name_path")
        assert sorted(r[0] for r in got) == ["bar", "foo"]
    finally:
        monkeypatch.undo()
        repo.close()


def test_rows_tolerates_a_lock_without_is_owned(tmp_path, monkeypatch):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    monkeypatch.setattr(repo.store, "writer_lock", threading.Lock())
    try:
        got = store.rows(repo.store, "MATCH (s:Symbol) RETURN s.name_path")
        assert sorted(r[0] for r in got) == ["bar", "foo"]
    finally:
        repo.close()


def test_reader_pool_get_times_out_busy(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    try:
        pool = store.ReaderPool(repo.store.db, 1)
        first = pool.get()
        t0 = time.monotonic()
        with pytest.raises(store.PoolBusyError):
            pool.get(timeout=0.05)
        assert time.monotonic() - t0 < 2
        pool.put(first)
        pool.close()
    finally:
        repo.close()


def test_write_planning_gets_a_reader_when_reads_are_saturated(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_READ_CONCURRENCY", "1")
    monkeypatch.setenv("ZHAO_WRITE_CONCURRENCY", "1")
    monkeypatch.setenv("ZHAO_READ_WAIT_S", "0.2")
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def reader():
        try:
            with store.read_view(repo.store):
                entered.set()
                release.wait(5)
        except BaseException as exc:  # surfaced on the main thread below
            errors.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    assert entered.wait(5)
    try:
        res = tx.text_edit(repo, "a.demo", "return 1", "return 7", apply=True, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True
    finally:
        release.set()
        t.join(5)
    assert not errors
    repo.close()


# --- 4. limits: bounded queue and bounded wait, reported in status ------------------------


def test_limit_queue_bound_refuses_busy():
    lim = limits.Limit("writes", 1, max_waiting=1)
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with lim:
            entered.set()
            release.wait(5)

    def waiter():
        try:
            with lim:
                pass
        except limits.LimitBusy:
            pass

    h = threading.Thread(target=holder)
    h.start()
    entered.wait(5)
    w = threading.Thread(target=waiter)
    w.start()
    deadline = time.monotonic() + 5
    while lim.snapshot()["waiting"] != 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert lim.snapshot() == {"limit": 1, "in_use": 1, "waiting": 1}
    with pytest.raises(limits.LimitBusy):
        lim.__enter__()
    release.set()
    h.join(5)
    w.join(5)
    assert lim.snapshot() == {"limit": 1, "in_use": 0, "waiting": 0}


def test_limit_wait_times_out(monkeypatch):
    monkeypatch.setenv("ZHAO_LIMIT_WAIT_S", "0.05")
    lim = limits.Limit("writes", 1)
    with lim:
        with pytest.raises(limits.LimitBusy):
            lim.__enter__()
    assert lim.snapshot()["waiting"] == 0


def test_write_tool_refuses_busy_when_no_slot(tmp_path: Path, ctxs, monkeypatch):
    monkeypatch.setenv("ZHAO_WRITE_CONCURRENCY", "1")
    monkeypatch.setenv("ZHAO_LIMIT_WAIT_S", "0.05")
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    root = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    c = ctxs()
    ok(S.activate_repo(c, str(root)))
    with limits.writes():
        refused(S.text_edit(c, "a.demo", "return 1", "return 4", apply=True), "busy")
    assert (root / "a.demo").read_text() == A_SRC
    assert ok(S.status(c))["limits"]["writes"]["waiting"] == 0


class _Slot:
    """Stand-in limiter that records every attempted acquisition."""

    def __init__(self, calls: list[int]) -> None:
        self.calls = calls

    def __enter__(self):
        self.calls.append(1)
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def test_reindex_takes_a_write_slot(tmp_path: Path, ctxs, monkeypatch):
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    root = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    c = ctxs()
    ok(S.activate_repo(c, str(root)))
    reads: list[int] = []
    writes: list[int] = []
    monkeypatch.setattr(limits, "reads", lambda: _Slot(reads))
    monkeypatch.setattr(limits, "writes", lambda: _Slot(writes))
    ok(S.reindex(c))
    assert writes and not reads


def test_undo_preview_reads_and_apply_writes(tmp_path: Path, ctxs, monkeypatch):
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    root = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    c = ctxs()
    ok(S.activate_repo(c, str(root)))
    ok(S.text_edit(c, path="a.demo", find="return 1", replace="return 2", apply=True))
    reads: list[int] = []
    writes: list[int] = []
    monkeypatch.setattr(limits, "reads", lambda: _Slot(reads))
    monkeypatch.setattr(limits, "writes", lambda: _Slot(writes))
    ok(S.undo(c, path="a.demo", apply=False))
    assert reads and not writes
    reads.clear()
    ok(S.undo(c, path="a.demo", apply=True))
    assert writes and not reads


def test_check_tool_takes_a_check_slot(tmp_path: Path, monkeypatch):
    from zhao import checks

    root = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    monkeypatch.setattr(checks, "check_repo", lambda *a, **k: checks.CheckResult(ok=True))
    slots: list[int] = []
    monkeypatch.setattr(limits, "checks", lambda: _Slot(slots))
    ok(S.check(str(root)))
    assert slots


# --- 5. retained bytes only for a snapshot that predates the retiring commit --------------


def test_external_drift_is_stale_even_if_indexed_bytes_are_retained(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    try:
        # An earlier commit retired these bytes and a later one restored them: still retained,
        # but retired at or before the current generation.
        repo.store.versions.retain(A_SRC.encode(), repo.store._gen)
        (tmp_path / "repo" / "a.demo").write_text(A_SRC.replace("return 1", "return 99"))
        with store.read_view(repo.store):
            with pytest.raises(nav.NavError) as err:
                nav.outline(repo, "a.demo", pack_registry=reg)
        assert err.value.code == "stale_revision"
    finally:
        repo.close()


def test_snapshot_bytes_only_for_older_snapshot(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    try:
        s = repo.store
        sha_old = s.versions.retain(b"old", s._gen)
        sha_new = s.versions.retain(b"new", s._gen + 1)
        assert store.snapshot_bytes(s, sha_new) is None  # no snapshot bound
        with store.read_view(s):
            assert store.current_snapshot(s) is not None
            assert store.snapshot_bytes(s, sha_old) is None
            assert store.snapshot_bytes(s, sha_new) == b"new"
    finally:
        repo.close()


# --- 6. transaction_status needs no write slot ----------------------------------------------


def test_transaction_status_does_not_take_a_write_slot(tmp_path: Path, ctxs, monkeypatch):
    monkeypatch.setenv("ZHAO_WRITE_CONCURRENCY", "1")
    monkeypatch.setenv("ZHAO_LIMIT_WAIT_S", "0.05")
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    root = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    c = ctxs()
    ok(S.activate_repo(c, str(root)))
    t = ok(S.begin_transaction(c))["tx"]
    ok(S.text_edit(c, "a.demo", "return 1", "return 4", tx=t))
    with limits.writes():
        st = ok(S.transaction_status(c, tx=t))
    assert st["would_commit"] is True and len(st["ops"]) == 1
    ok(S.abort_transaction(c, tx=t))
    refused(S.transaction_status(c, tx=t), "tx_aborted")


# --- 7. ZHAO_VERSION_BYTES parse never raises ------------------------------------------------


@pytest.mark.parametrize("raw", ["256M", "", "-5", "0", "abc"])
def test_version_cap_tolerates_bad_values(monkeypatch, raw):
    monkeypatch.setenv("ZHAO_VERSION_BYTES", raw)
    assert store._version_cap_bytes() == 256 * 1024 * 1024


def test_version_cap_reads_integer(monkeypatch):
    monkeypatch.setenv("ZHAO_VERSION_BYTES", "1024")
    assert store._version_cap_bytes() == 1024


# --- 8. a staged path that became a directory is a write conflict, not a raw error ---------


def test_staged_path_turned_directory_is_a_conflict(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC, "b.demo": B_SRC}, reg)
    try:
        t = txn.begin(repo)["tx"]
        assert txn.stage(repo, t, "replace_body", [
            {"op": "replace_body", "path": "b.demo", "name_path": "baz", "code": "return 30"},
        ], pack_registry=reg)["ok"] is True
        target = tmp_path / "repo" / "b.demo"
        target.unlink()
        target.mkdir()
        st = txn.status(repo, t, pack_registry=reg)
        assert st["would_commit"] is False
        assert any(c["kind"] == "write" and c["path"] == "b.demo" for c in st["conflicts"])
        res = txn.commit(repo, t, pack_registry=reg)
        # A refusal envelope (the path resolver rejects a directory target), never a raw error.
        assert res["applied"] is False and res["tx_state"] == "open" and res["error"]["code"]
    finally:
        repo.close()
