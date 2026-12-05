"""Transaction engine: begin / stage / status / abort (spec §6.1)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import tx, txn, txstore

SRC = (
    "def foo():\n"
    "    x = 1\n"
    "\n"
    "    return 1\n"
)


def _open(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SRC}, reg)
    return repo, reg


def test_begin_shape(tmp_path: Path):
    repo, _reg = _open(tmp_path)
    try:
        out = txn.begin(repo, label="demo")
        assert out["ok"] is True
        assert out["tx"].startswith("t_")
        assert out["isolation"] == "snapshot"
        assert out["label"] == "demo"
        assert out["base_gen"] == repo.store._gen
        assert out["expires_at"] > 0
        assert out["contention"] == []
    finally:
        repo.close()


def test_two_replace_body_ops_compose_without_touching_disk(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        first = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)
        assert first["ok"] is True and first["staged"] is True and first["op_index"] == 0
        second = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 3"},
        ], pack_registry=reg)
        assert second["ok"] is True and second["op_index"] == 1
        assert "-    return 2" in second["diff"] and "+    return 3" in second["diff"]
        assert (tmp_path / "repo" / "a.demo").read_text(encoding="utf-8") == SRC
        status = txn.status(repo, tx_id, pack_registry=reg)
        assert [o["op_index"] for o in status["ops"]] == [0, 1]
        assert "return 3" in status["diff"] and "return 1" in status["diff"]
        assert status["would_commit"] is True and status["conflicts"] == []
        assert status["validation"]["a.demo"]["ok"] is True
    finally:
        repo.close()


def test_bad_target_refuses_and_records_nothing(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        bad = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "no_such_fn", "code": "pass"},
        ], pack_registry=reg)
        assert bad["ok"] is False
        assert bad["staged"] is False
        assert bad["tx"] == tx_id
        assert txstore.ops(txn.txstore_for(repo), tx_id) == []
    finally:
        repo.close()


def test_create_file_then_replace_body_in_one_tx(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        created = txn.stage(repo, tx_id, "create_file", [
            {"op": "create_file", "path": "new.demo", "content": "def bar():\n    return 1\n"},
        ], pack_registry=reg)
        assert created["ok"] is True and created["staged"] is True
        edited = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "new.demo", "name_path": "bar", "code": "return 2"},
        ], pack_registry=reg)
        assert edited["ok"] is True and edited["op_index"] == 1
        assert not (tmp_path / "repo" / "new.demo").exists()
        status = txn.status(repo, tx_id, pack_registry=reg)
        assert status["would_commit"] is True
        assert "new.demo" in status["diff"] and "return 2" in status["diff"]
    finally:
        repo.close()


def test_outside_write_makes_status_report_conflict(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)["ok"] is True
        assert txn.status(repo, tx_id, pack_registry=reg)["would_commit"] is True
        outside = tx.text_edit(repo, "a.demo", "return 1", "return 9", apply=True, pack_registry=reg)
        assert outside["applied"] is True
        status = txn.status(repo, tx_id, pack_registry=reg)
        assert status["would_commit"] is False
        assert len(status["conflicts"]) == 1
        conflict = status["conflicts"][0]
        assert conflict["kind"] == "write"
        assert conflict["path"] == "a.demo"
        assert conflict["ops"] == [0]
        assert conflict["base_revision"] != conflict["current_revision"]
    finally:
        repo.close()


def test_abort_then_stage_is_refused(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        aborted = txn.abort(repo, tx_id)
        assert aborted == {"ok": True, "tx": tx_id, "tx_state": "aborted"}
        assert (tmp_path / "repo" / "a.demo").read_text(encoding="utf-8") == SRC
        refused = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)
        assert refused["ok"] is False
        assert refused["error"]["code"] == "tx_aborted"
    finally:
        repo.close()


def test_unknown_tx_is_reported(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        out = txn.stage(repo, "t_" + "0" * 32, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)
        assert out["ok"] is False
        assert out["error"]["code"] == "unknown_tx"
    finally:
        repo.close()


def test_repo_close_closes_tx_store(tmp_path: Path):
    repo, _reg = _open(tmp_path)
    tx_id = txn.begin(repo)["tx"]
    ts = txn.txstore_for(repo)
    assert repo.store._txstore is ts
    repo.close()
    assert repo.store._txstore is None
    try:
        ts.conn.execute("SELECT 1 FROM txs WHERE tx = ?", (tx_id,))
    except sqlite3.ProgrammingError:
        pass
    else:
        raise AssertionError("tx store connection should be closed")



def test_concurrent_stages_on_one_tx_keep_every_op(tmp_path: Path):
    import threading

    reg = _registry(TxDemoPack())
    lines = "".join(f"v{i} = {i}\n" for i in range(8))
    repo = _activate(tmp_path, {"a.demo": lines}, reg)
    try:
        t = txn.begin(repo)["tx"]
        results: list[dict] = []

        def worker(i: int) -> None:
            edit = {"op": "text_edit", "path": "a.demo", "find": f"v{i} = {i}\n", "replace": f"v{i} = {i * 10}\n"}
            results.append(txn.stage(repo, t, "text_edit", [edit], pack_registry=reg))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        assert all(r["ok"] for r in results), results
        staged = txstore.files(txn.txstore_for(repo), t)["a.demo"][2].decode()
        assert staged == "".join(f"v{i} = {i * 10}\n" for i in range(8))
        assert sorted(r["op_index"] for r in results) == list(range(8))
    finally:
        repo.close()
