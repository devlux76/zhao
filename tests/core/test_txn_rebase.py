"""Transaction rebase: replay staged ops onto the new committed state (spec §6.5)."""

from __future__ import annotations

from pathlib import Path

from tests.core.test_mcp_and_cli import _isolated, ctxs, mkrepo, ok, refused  # noqa: F401
from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import mcp_server as S
from zhao import plugins, tx, txn
from zhao.plugins import PackRegistry

A_SRC = "def foo():\n    return 1\n\ndef bar():\n    return 2\n"


def _open(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": A_SRC}, reg)
    return repo, reg


def _disk(tmp_path: Path, rel: str) -> str:
    return (tmp_path / "repo" / rel).read_text(encoding="utf-8")


def _stage_foo(repo, reg, tx_id: str) -> None:
    res = txn.stage(repo, tx_id, "replace_body", [
        {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 10"},
    ], pack_registry=reg)
    assert res["ok"] is True


def test_outside_edit_to_other_symbol_rebases_cleanly(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        _stage_foo(repo, reg, tx_id)
        outside = tx.text_edit(repo, "a.demo", "return 2", "return 5", apply=True, pack_registry=reg)
        assert outside["applied"] is True

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["error"]["code"] == "tx_conflict" and res["tx_state"] == "open"
        assert res["rebaseable"] is True
        assert res["rebase_preview"] == {"replayed": [0], "failed": []}

        done = txn.commit(repo, tx_id, rebase=True, pack_registry=reg)
        assert done["ok"] is True and done["applied"] is True and done["tx_state"] == "committed"
        text = _disk(tmp_path, "a.demo")
        assert "return 10" in text and "return 5" in text
    finally:
        repo.close()


def test_outside_edit_to_same_symbol_is_not_rebaseable(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        _stage_foo(repo, reg, tx_id)
        outside = tx.text_edit(repo, "a.demo", "return 1", "return 9", apply=True, pack_registry=reg)
        assert outside["applied"] is True
        before = _disk(tmp_path, "a.demo")

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["rebaseable"] is False
        assert res["rebase_preview"]["failed"] == [{"op": 0, "code": "symbol_changed"}]

        refused_res = txn.commit(repo, tx_id, rebase=True, pack_registry=reg)
        assert refused_res["applied"] is False and refused_res["tx_state"] == "open"
        assert refused_res["error"]["code"] == "tx_conflict"
        assert refused_res["rebaseable"] is False
        assert _disk(tmp_path, "a.demo") == before
        assert txn.abort(repo, tx_id)["tx_state"] == "aborted"
    finally:
        repo.close()


def test_text_edit_whose_find_vanished_fails_with_plan_error(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        res = txn.stage(repo, tx_id, "text_edit", [
            {"op": "text_edit", "path": "a.demo", "find": "return 1", "replace": "return 3"},
        ], pack_registry=reg)
        assert res["ok"] is True
        outside = tx.text_edit(repo, "a.demo", "return 1", "return 7", apply=True, pack_registry=reg)
        assert outside["applied"] is True

        out = txn.commit(repo, tx_id, pack_registry=reg)
        assert out["rebaseable"] is False
        failed = out["rebase_preview"]["failed"]
        assert len(failed) == 1 and failed[0]["op"] == 0
        assert failed[0]["code"] not in (None, "symbol_changed")
    finally:
        repo.close()


def test_mcp_commit_transaction_rebase(tmp_path: Path, ctxs):
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    repo = mkrepo(tmp_path, "r", {"a.demo": A_SRC})
    c = ctxs()
    ok(S.activate_repo(c, str(repo)))
    tx_id = ok(S.begin_transaction(c))["tx"]
    ok(S.text_edit(c, "a.demo", "return 1", "return 10", tx=tx_id))
    ok(S.text_edit(c, "a.demo", "return 2", "return 5", apply=True))

    body = refused(S.commit_transaction(c, tx=tx_id), "tx_conflict")
    assert body["rebaseable"] is True

    res = ok(S.commit_transaction(c, tx=tx_id, rebase=True))
    assert res["applied"] is True and res["batch_id"]
    text = (repo / "a.demo").read_text()
    assert "return 10" in text and "return 5" in text


def test_op_on_symbol_created_earlier_in_tx_replays(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        made = txn.stage(repo, tx_id, "insert_adjacent", [
            {"op": "insert_adjacent", "path": "a.demo", "name_path": "bar", "position": "after",
             "code": "def baz():\n    return 7"},
        ], pack_registry=reg)
        assert made["ok"] is True
        edited = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "baz", "code": "return 8"},
        ], pack_registry=reg)
        assert edited["ok"] is True
        outside = tx.text_edit(repo, "a.demo", "return 1", "return 9", apply=True, pack_registry=reg)
        assert outside["applied"] is True

        res = txn.commit(repo, tx_id, pack_registry=reg)
        assert res["rebaseable"] is True, res["rebase_preview"]
        done = txn.commit(repo, tx_id, rebase=True, pack_registry=reg)
        assert done["applied"] is True
        text = _disk(tmp_path, "a.demo")
        assert "return 9" in text and "def baz():\n    return 8" in text
    finally:
        repo.close()
