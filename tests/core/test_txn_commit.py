"""Transaction commit: one journal batch, refusals keep the tx open (spec §6.3-6.4)."""

from __future__ import annotations

import threading
from pathlib import Path

from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import indexer, mcp_server, tx, tx_commit, txn

A_SRC = (
    "def foo():\n"
    "    x = 1\n"
    "\n"
    "    return 1\n"
)
B_SRC = "def bar():\n    return 0\n"


def _open(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC, "b.demo": B_SRC}, reg)
    return repo, reg


def _disk(tmp_path: Path, rel: str) -> str:
    return (tmp_path / "repo" / rel).read_text(encoding="utf-8")


def test_two_files_commit_as_one_batch_and_undo_restores_both(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "text_edit", [
            {"op": "text_edit", "path": "a.demo", "find": "x = 1", "replace": "x = 5"},
        ], pack_registry=reg)["ok"] is True
        assert txn.stage(repo, tx_id, "text_edit", [
            {"op": "text_edit", "path": "a.demo", "find": "return 1", "replace": "return 2"},
        ], pack_registry=reg)["ok"] is True
        assert txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "b.demo", "name_path": "bar", "code": "return 7"},
        ], pack_registry=reg)["ok"] is True

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True
        assert res["tx_state"] == "committed" and res["batch_id"]
        assert _disk(tmp_path, "a.demo") == A_SRC.replace("return 1", "return 2").replace("x = 1", "x = 5")
        assert _disk(tmp_path, "b.demo") == B_SRC.replace("return 0", "return 7")

        undone = mcp_server._undo(repo, None, res["batch_id"], True)
        assert undone.get("ok") is True
        assert _disk(tmp_path, "a.demo") == A_SRC
        assert _disk(tmp_path, "b.demo") == B_SRC

        again = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 3"},
        ], pack_registry=reg)
        assert again["ok"] is False and again["error"]["code"] == "tx_committed"
    finally:
        repo.close()


def test_empty_commit_applies_with_no_batch(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res == {
            "ok": True,
            "applied": True,
            "tx": tx_id,
            "tx_state": "committed",
            "batch_id": None,
            "paths": [],
        }
    finally:
        repo.close()


def test_write_conflict_keeps_tx_open_and_abort_works(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)["ok"] is True
        outside = tx.text_edit(repo, "a.demo", "return 1", "return 9", apply=True, pack_registry=reg)
        assert outside["applied"] is True

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["ok"] is False and res["applied"] is False
        assert res["error"]["code"] == "tx_conflict"
        assert res["tx_state"] == "open"
        assert res["conflicts"][0]["kind"] == "write"
        assert res["conflicts"][0]["path"] == "a.demo"
        assert res["conflicts"][0]["ops"] == [0]
        assert _disk(tmp_path, "a.demo") == A_SRC.replace("return 1", "return 9")

        aborted = txn.abort(repo, tx_id)
        assert aborted == {"ok": True, "tx": tx_id, "tx_state": "aborted"}
    finally:
        repo.close()


def test_read_conflict_names_the_deleted_name(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        staged = txn.stage(repo, tx_id, "delete", [
            {"op": "delete", "path": "a.demo", "name_path": "foo", "force": False},
        ], pack_registry=reg)
        assert staged["ok"] is True, staged

        outside = tx.text_edit(repo, "b.demo", "return 0", "return call(foo)", apply=True, pack_registry=reg)
        assert outside["applied"] is True

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["ok"] is False and res["error"]["code"] == "tx_conflict"
        assert res["tx_state"] == "open"
        read = [c for c in res["conflicts"] if c["kind"] == "read"]
        assert read and "foo" in read[0]["names"]
        assert read[0]["ops"] == [0]
        assert _disk(tmp_path, "a.demo") == A_SRC
    finally:
        repo.close()


def test_has_callers_over_final_state_keeps_tx_open(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "delete", [
            {"op": "delete", "path": "a.demo", "name_path": "foo", "force": False},
        ], pack_registry=reg)["ok"] is True
        assert txn.stage(repo, tx_id, "text_edit", [
            {"op": "text_edit", "path": "b.demo", "find": "return 0", "replace": "return call(foo)"},
        ], pack_registry=reg)["ok"] is True

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["ok"] is False and res["applied"] is False
        assert res["error"]["code"] == "has_callers"
        assert res["error"]["name"] == "foo"
        assert res["error"]["path"] == "b.demo"
        assert res["error"]["ops"] == [0]
        assert res["tx_state"] == "open"
        assert _disk(tmp_path, "a.demo") == A_SRC
    finally:
        repo.close()


def test_epoch_change_reports_history_truncated(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "delete", [
            {"op": "delete", "path": "a.demo", "name_path": "foo", "force": False},
        ], pack_registry=reg)["ok"] is True
        repo.store.epoch = "other"

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["ok"] is False and res["error"]["code"] == "tx_conflict"
        assert res["conflicts"] == [{"kind": "history_truncated", "ops": [0]}]
        assert res["tx_state"] == "open"
        assert _disk(tmp_path, "a.demo") == A_SRC
    finally:
        repo.close()


def test_reindex_reports_history_truncated(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "delete", [
            {"op": "delete", "path": "a.demo", "name_path": "foo", "force": False},
        ], pack_registry=reg)["ok"] is True
        # A caller appears outside the transaction, then a reindex publishes it. The
        # reindex advances no CommitRecord (and cannot: it is not a journaled write),
        # so it must retire the epoch instead of leaving the tx blind.
        (tmp_path / "repo" / "b.demo").write_text(
            "def bar():\n    call(foo)\n    return 0\n", encoding="utf-8"
        )
        indexer.index_repo(tmp_path / "repo", repo.store, pack_registry=reg)

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["ok"] is False and res["applied"] is False
        assert res["error"]["code"] == "tx_conflict"
        assert res["conflicts"] == [{"kind": "history_truncated", "ops": [0]}]
        assert res["tx_state"] == "open"
        assert _disk(tmp_path, "a.demo") == A_SRC
    finally:
        repo.close()


def test_reindex_inside_commit_gap_refuses_commit(tmp_path: Path, monkeypatch):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "delete", [
            {"op": "delete", "path": "a.demo", "name_path": "foo", "force": False},
        ], pack_registry=reg)["ok"] is True
        real_prepare = tx_commit.prepare_commit

        def reindex_after_early_check(*args, **kwargs):
            # The early epoch check in txn has passed; a reindex lands before the locked write.
            indexer.index_repo(tmp_path / "repo", repo.store, pack_registry=reg)
            return real_prepare(*args, **kwargs)

        monkeypatch.setattr(tx_commit, "prepare_commit", reindex_after_early_check)
        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["ok"] is False and res["applied"] is False
        assert res["error"]["code"] == "tx_conflict"
        assert res["conflicts"] == [{"kind": "history_truncated", "ops": [0]}]
        assert res["tx_state"] == "open"
        assert _disk(tmp_path, "a.demo") == A_SRC
    finally:
        repo.close()


def test_apply_batch_delete_reindex_inside_commit_gap_refuses_commit(tmp_path: Path, monkeypatch):
    repo, reg = _open(tmp_path)
    try:
        real_prepare = tx_commit.prepare_commit

        def caller_then_reindex(*args, **kwargs):
            # A new caller lands in another file and a reindex publishes it after the batch is planned.
            (tmp_path / "repo" / "b.demo").write_text("def bar():\n    call(foo)\n    return 0\n", encoding="utf-8")
            indexer.index_repo(tmp_path / "repo", repo.store, pack_registry=reg)
            return real_prepare(*args, **kwargs)

        monkeypatch.setattr(tx_commit, "prepare_commit", caller_then_reindex)
        res = tx.apply_batch(repo, [
            {"op": "delete", "path": "a.demo", "name_path": "foo", "force": False},
        ], apply=True, pack_registry=reg)
        assert res["ok"] is False and res["applied"] is False
        assert res["error"]["code"] == "stale_revision"
        assert res["error"]["reason"] == "history_truncated"
        assert _disk(tmp_path, "a.demo") == A_SRC
    finally:
        repo.close()


def test_delete_reindex_inside_commit_gap_refuses_commit(tmp_path: Path, monkeypatch):
    repo, reg = _open(tmp_path)
    try:
        real_prepare = tx_commit.prepare_commit

        def caller_then_reindex(*args, **kwargs):
            # A new caller lands in another file and a reindex publishes it after the delete is planned.
            (tmp_path / "repo" / "b.demo").write_text("def bar():\n    call(foo)\n    return 0\n", encoding="utf-8")
            indexer.index_repo(tmp_path / "repo", repo.store, pack_registry=reg)
            return real_prepare(*args, **kwargs)

        monkeypatch.setattr(tx_commit, "prepare_commit", caller_then_reindex)
        res = tx.delete(repo, "a.demo", "foo", apply=True, pack_registry=reg)
        assert res["ok"] is False and res["applied"] is False
        assert res["error"]["code"] == "stale_revision"
        assert res["error"]["reason"] == "history_truncated"
        assert _disk(tmp_path, "a.demo") == A_SRC
    finally:
        repo.close()


def test_refused_multi_file_stage_writes_nothing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ZHAO_TX_MAX_BYTES", "40")
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        first = txn.stage(repo, tx_id, "text_edit", [
            {"op": "text_edit", "path": "a.demo", "find": "x = 1", "replace": "x = 5"},
        ], pack_registry=reg)
        assert first["ok"] is True
        refused = txn.stage(repo, tx_id, "apply_batch", [
            {"op": "text_edit", "path": "a.demo", "find": "x = 5", "replace": "x = 6"},
            {"op": "text_edit", "path": "b.demo", "find": "return 0", "replace": "return 9"},
        ], pack_registry=reg)
        assert refused["ok"] is False
        assert refused["error"]["code"] == "tx_too_large"
        state = txn.status(repo, tx_id)
        assert [op["tool"] for op in state["ops"]] == ["text_edit"]
        assert "b.demo" not in state["diff"] and "x = 6" not in state["diff"]
        # The refused batch's files were never pinned or staged, so committing applies
        # only the earlier overlay and leaves b.demo untouched.
        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["applied"] is True
        assert "x = 5" in _disk(tmp_path, "a.demo")
        assert _disk(tmp_path, "b.demo") == B_SRC
    finally:
        repo.close()


def test_abort_waits_for_an_in_flight_commit(tmp_path: Path, monkeypatch):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        assert txn.stage(repo, tx_id, "text_edit", [
            {"op": "text_edit", "path": "a.demo", "find": "x = 1", "replace": "x = 5"},
        ], pack_registry=reg)["ok"] is True

        inside = threading.Event()
        release = threading.Event()
        real = tx_commit.commit_plan

        def paused(*args, **kwargs):
            inside.set()
            assert release.wait(5)
            return real(*args, **kwargs)

        monkeypatch.setattr(tx_commit, "commit_plan", paused)
        result: dict = {}
        commit_thread = threading.Thread(
            target=lambda: result.update(txn.commit(repo, tx_id, pack_registry=reg))
        )
        commit_thread.start()
        assert inside.wait(5)
        abort_done = threading.Event()
        abort_thread = threading.Thread(
            target=lambda: (txn.abort(repo, tx_id), abort_done.set())
        )
        try:
            abort_thread.start()
            # The abort must not slip between the commit's validation and its writes.
            assert not abort_done.wait(0.2)
        finally:
            release.set()
        commit_thread.join(10)
        abort_thread.join(10)
        assert result["applied"] is True
        assert "x = 5" in _disk(tmp_path, "a.demo")
    finally:
        repo.close()
