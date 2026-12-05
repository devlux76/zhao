"""Transaction contention hints, idle expiry and sweep, busy (spec §6.1, §6.6)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import txn, txstore

SRC = (
    "def foo():\n"
    "    x = 1\n"
    "\n"
    "    return 1\n"
)


def _open(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SRC, "b.demo": SRC}, reg)
    return repo, reg


def _backdate(repo, tx_id: str) -> None:
    ts = txn.txstore_for(repo)
    with ts.conn:
        ts.conn.execute("UPDATE txs SET last_used = 0 WHERE tx = ?", (tx_id,))


def test_overlapping_stage_reports_contention_without_token(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        first_tx = txn.begin(repo, label="first")["tx"]
        first = txn.stage(repo, first_tx, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)
        assert first["contention"] == []

        second_tx = txn.begin(repo, label="second")["tx"]
        second = txn.stage(repo, second_tx, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 3"},
        ], pack_registry=reg)
        assert second["ok"] is True
        assert second["contention"] == [
            {
                "by": "first",
                "tx_hint": hashlib.sha256(first_tx.encode()).hexdigest()[:8],
                "paths": ["a.demo"],
            }
        ]
        assert len(second["contention"][0]["tx_hint"]) == 8
        assert first_tx not in repr(second)

        status = txn.status(repo, second_tx, pack_registry=reg)
        assert status["contention"][0]["by"] == "first"
        assert first_tx not in repr(status)
    finally:
        repo.close()


def test_disjoint_files_have_no_contention(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        first_tx = txn.begin(repo)["tx"]
        txn.stage(repo, first_tx, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)
        second_tx = txn.begin(repo)["tx"]
        second = txn.stage(repo, second_tx, "replace_body", [
            {"op": "replace_body", "path": "b.demo", "name_path": "foo", "code": "return 3"},
        ], pack_registry=reg)
        assert second["ok"] is True
        assert second["contention"] == []
    finally:
        repo.close()


def test_expired_stage_keeps_diff_visible(tmp_path: Path):
    repo, reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        staged = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 2"},
        ], pack_registry=reg)
        assert staged["staged"] is True
        _backdate(repo, tx_id)

        out = txn.stage(repo, tx_id, "replace_body", [
            {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 3"},
        ], pack_registry=reg)
        assert out["ok"] is False
        assert out["error"]["code"] == "tx_expired"
        assert out["tx_state"] == "expired"
        assert "-    return 1" in out["diff"] and "+    return 2" in out["diff"]
        assert "return 3" not in out["diff"]
        assert (tmp_path / "repo" / "a.demo").read_text(encoding="utf-8") == SRC
    finally:
        repo.close()


def test_sweep_expires_idle_txs(tmp_path: Path):
    repo, _reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        _backdate(repo, tx_id)
        ts = txn.txstore_for(repo)
        assert txstore.sweep(ts) == [tx_id]
        assert txstore.open_txs(ts) == []
        assert txstore.sweep(ts) == []
    finally:
        repo.close()


def test_opening_store_sweeps_idle_txs(tmp_path: Path):
    repo, _reg = _open(tmp_path)
    try:
        tx_id = txn.begin(repo)["tx"]
        _backdate(repo, tx_id)
        repo.store._txstore = None  # force re-activation of the store
        ts = txn.txstore_for(repo)
        assert [info.tx for info in txstore.open_txs(ts)] == []
    finally:
        repo.close()


def test_busy_when_open_tx_limit_reached(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ZHAO_MAX_OPEN_TX", "1")
    repo, _reg = _open(tmp_path)
    try:
        assert txn.begin(repo)["ok"] is True
        out = txn.begin(repo)
        assert out["ok"] is False
        assert out["error"]["code"] == "busy"
    finally:
        repo.close()
