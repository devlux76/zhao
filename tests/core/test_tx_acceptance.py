"""Transaction acceptance tests (spec docs/specs/http-concurrency.md §8, "Transactions")."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import checks, journal, mcp_server, nav, store, tx, txn

A_SRC = "def foo():\n    x = 1\n\n    return 1\n"
B_SRC = "def bar():\n    return 0\n"
X_SRC = "def xfn():\n    return 5\n"
Y_SRC = "def yfn():\n    return 6\n"


def _open(root: Path, extra: dict[str, str] | None = None):
    reg = _registry(TxDemoPack())
    files = {"a.demo": A_SRC, "b.demo": B_SRC, **(extra or {})}
    return _activate(root, files, reg), reg


def _disk(root: Path, rel: str) -> str:
    return (root / "repo" / rel).read_text(encoding="utf-8")


def _batch_ids(repo) -> set[str]:
    j = repo.open_journal()
    try:
        return {row[0] for row in j.conn.execute("SELECT DISTINCT batch_id FROM undo_entries")}
    finally:
        journal.close_journal(j)


def test_staged_edit_is_invisible_outside_its_tx_and_visible_inside(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        before = nav.outline(repo, "a.demo", pack_registry=reg)["revision"]
        t = txn.begin(repo)["tx"]
        assert txn.stage(repo, t, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)["ok"] is True
        assert nav.outline(repo, "a.demo", pack_registry=reg)["revision"] == before
        overlay = txn.read_overlay(repo, t)
        assert b"return 2" in overlay["a.demo"]
        assert nav.outline(repo, "a.demo", pack_registry=reg, overlay=overlay)["revision"] != before
        assert _disk(tmp_path, "a.demo") == A_SRC
        txn.abort(repo, t)
    finally:
        repo.close()


def test_open_transactions_take_no_lock_on_begin(tmp_path: Path):
    repo, reg = _open(tmp_path)
    txs = []
    try:
        for i in range(64):
            t = txn.begin(repo)["tx"]
            assert txn.stage(repo, t, "replace_body", [
                {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": f"return {100 + i}"},
            ], pack_registry=reg)["ok"] is True
            txs.append(t)
        res = tx.text_edit(repo, "a.demo", "return 1", "return 9", apply=True, pack_registry=reg)
        assert res["applied"] is True, res
        assert "return 9" in _disk(tmp_path, "a.demo")
        assert all(txn.status(repo, t, pack_registry=reg)["tx_state"] == "open" for t in txs)
    finally:
        for t in txs:
            txn.abort(repo, t)
        repo.close()


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_disjoint_transactions_both_commit_in_either_order(tmp_path: Path, order: str):
    repo, reg = _open(tmp_path)
    try:
        ta = txn.begin(repo)["tx"]
        tb = txn.begin(repo)["tx"]
        assert txn.stage(repo, ta, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)["ok"] is True
        assert txn.stage(repo, tb, "replace_body", [
            {"op": "replace_body", "path": "b.demo", "name_path": "bar", "code": "return 7"},
        ], pack_registry=reg)["ok"] is True
        txs = {"a": ta, "b": tb}
        for name in order:
            res = txn.commit(repo, txs[name], pack_registry=reg)
            assert res["ok"] is True and res["applied"] is True, res
        assert "return 2" in _disk(tmp_path, "a.demo")
        assert "return 7" in _disk(tmp_path, "b.demo")
    finally:
        repo.close()


def test_same_symbol_race_second_commit_conflicts_without_a_batch(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        ta = txn.begin(repo)["tx"]
        tb = txn.begin(repo)["tx"]
        for t, code in ((ta, "return 2"), (tb, "return 3")):
            assert txn.stage(repo, t, "replace_body", [
                {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": code},
            ], pack_registry=reg)["ok"] is True
        before = _batch_ids(repo)
        ra = txn.commit(repo, ta, pack_registry=reg)
        assert ra["applied"] is True and ra["batch_id"], ra
        rb = txn.commit(repo, tb, pack_registry=reg)
        assert rb["ok"] is False and rb["applied"] is False, rb
        assert rb["error"]["code"] == "tx_conflict" and rb["rebaseable"] is False, rb
        assert [c["kind"] for c in rb["conflicts"]] == ["write"], rb["conflicts"]
        assert not rb.get("batch_id")
        assert "return 2" in _disk(tmp_path, "a.demo")
        assert "return 3" not in _disk(tmp_path, "a.demo")
        assert _batch_ids(repo) - before == {ra["batch_id"]}
        txn.abort(repo, tb)
    finally:
        repo.close()


@pytest.mark.parametrize("isolation", ["serializable", "snapshot"])
def test_read_set_conflicts_only_under_serializable(tmp_path: Path, isolation: str):
    repo, reg = _open(tmp_path, {"x.demo": X_SRC, "y.demo": Y_SRC})
    try:
        t = txn.begin(repo, isolation=isolation)["tx"]
        txn.record_reads(repo, t, paths=("x.demo",))
        assert txn.stage(repo, t, "replace_body", [
            {"op": "replace_body", "path": "y.demo", "name_path": "yfn", "code": "return 7"},
        ], pack_registry=reg)["ok"] is True
        outside = tx.text_edit(repo, "x.demo", "return 5", "return 8", apply=True, pack_registry=reg)
        assert outside["applied"] is True, outside
        res = txn.commit(repo, t, pack_registry=reg)
        if isolation == "serializable":
            assert res["ok"] is False and res["error"]["code"] == "tx_conflict", res
            reads = [c for c in res["conflicts"] if c["kind"] == "read"]
            assert reads and "x.demo" in str(reads[0]), res["conflicts"]
            assert "return 7" not in _disk(tmp_path, "y.demo")
            txn.abort(repo, t)
        else:
            assert res["ok"] is True and res["applied"] is True, res
            assert "return 7" in _disk(tmp_path, "y.demo")
    finally:
        repo.close()


def test_whole_tx_passes_through_unparsable_state_and_checks_once(tmp_path: Path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(checks, "check_repo", lambda p, **kw: calls.append(p) or checks.CheckResult(ok=True))
    repo, reg = _open(tmp_path)
    try:
        t = txn.begin(repo)["tx"]
        ops = [
            {"op": "text_edit", "path": "a.demo", "find": "x = 1", "replace": "x = 5"},
            {"op": "text_edit", "path": "a.demo", "find": "x = 5", "replace": "x = !ERROR"},
            {"op": "text_edit", "path": "a.demo", "find": "x = !ERROR", "replace": "x = 9"},
        ]
        for op in ops:
            assert txn.stage(repo, t, "text_edit", [op], pack_registry=reg)["ok"] is True
        res = txn.commit(repo, t, check=True, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True, res
        assert len(calls) == 1, calls
        text = _disk(tmp_path, "a.demo")
        assert "x = 9" in text and "!ERROR" not in text
    finally:
        repo.close()


def test_multi_file_commit_is_never_seen_half_applied(tmp_path: Path):
    repo, reg = _open(tmp_path)

    def pair() -> tuple:
        return (
            nav.outline(repo, "a.demo", pack_registry=reg)["revision"],
            nav.outline(repo, "b.demo", pack_registry=reg)["revision"],
        )

    valid = [pair()]
    seen: list[tuple] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            with store.read_view(repo.store):
                seen.append(pair())

    th = threading.Thread(target=reader)
    th.start()
    try:
        for i in range(20):
            t = txn.begin(repo)["tx"]
            assert txn.stage(repo, t, "replace_body", [
                {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": f"return {200 + i}"},
                {"op": "replace_body", "path": "b.demo", "name_path": "bar", "code": f"return {300 + i}"},
            ], pack_registry=reg)["ok"] is True
            res = txn.commit(repo, t, pack_registry=reg)
            assert res["applied"] is True, res
            valid.append(pair())
    finally:
        stop.set()
        th.join()
        repo.close()
    assert seen
    assert set(seen) <= set(valid)


def test_staged_tx_survives_reopen_and_commits(tmp_path: Path):
    repo, reg = _open(tmp_path)
    t = txn.begin(repo)["tx"]
    assert txn.stage(repo, t, "replace_body", [
        {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
    ], pack_registry=reg)["ok"] is True
    repo.close()
    reopened = nav.activate_repo(tmp_path / "repo", state_dir=tmp_path / "state", pack_registry=reg)
    try:
        res = txn.commit(reopened, t, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True, res
        assert "return 2" in _disk(tmp_path, "a.demo")
    finally:
        reopened.close()


def test_undo_by_batch_id_restores_both_files_byte_for_byte(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        before = {rel: (tmp_path / "repo" / rel).read_bytes() for rel in ("a.demo", "b.demo")}
        t = txn.begin(repo)["tx"]
        assert txn.stage(repo, t, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
            {"op": "replace_body", "path": "b.demo", "name_path": "bar", "code": "return 7"},
        ], pack_registry=reg)["ok"] is True
        res = txn.commit(repo, t, pack_registry=reg)
        assert res["applied"] is True and res["batch_id"], res
        assert (tmp_path / "repo" / "b.demo").read_bytes() != before["b.demo"]
        undone = mcp_server._undo(repo, None, res["batch_id"], True)
        assert undone.get("ok") is True, undone
        for rel, data in before.items():
            assert (tmp_path / "repo" / rel).read_bytes() == data
    finally:
        repo.close()
