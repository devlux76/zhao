"""Prepare/execute seam of tx_commit: the container check runs outside the store lock."""

from __future__ import annotations

import threading
from typing import Any

from zhao import checks, tx_commit
from zhao.sdk import CheckSpec
from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry

SOURCE = "def foo():\n    return 1\n"


def _plan(old: bytes, new: bytes) -> tx_commit.PlannedWrite:
    return tx_commit.PlannedWrite(path="a.demo", pre_image=old, post_image=new)


def test_container_check_runs_outside_store_lock(tmp_path, monkeypatch):
    reg = _registry(TxDemoPack(CheckSpec("demo:1", ("demo-chk", "--stdin"), (".demo",))))
    repo = _activate(tmp_path, {"a.demo": SOURCE}, reg)
    probe: dict[str, Any] = {}

    def probe_check(root, *, files, overlay, pack_registry, **_kwargs):
        got: dict[str, bool] = {}

        def try_lock() -> None:
            got["acquired"] = repo.store.writer_lock.acquire(blocking=False)
            if got["acquired"]:
                repo.store.writer_lock.release()

        worker = threading.Thread(target=try_lock)
        worker.start()
        worker.join()
        probe.update(got)
        return {"ok": True}

    monkeypatch.setattr(checks, "check_repo", probe_check)
    old = (repo.root / "a.demo").read_bytes()
    new = b"def foo():\n    return 2\n"
    res = tx_commit.commit_plan(
        repo, [_plan(old, new)], check=True, apply=True, pack_registry=reg
    )
    assert probe == {"acquired": True}
    assert res["ok"] is True and res["applied"] is True
    assert res["check"] == {"ok": True}
    assert (repo.root / "a.demo").read_bytes() == new


def test_prepare_then_execute_matches_commit_plan(tmp_path):
    reg = _registry(TxDemoPack())
    new = b"def foo():\n    return 2\n"
    left = _activate(tmp_path / "left", {"a.demo": SOURCE}, reg)
    right = _activate(tmp_path / "right", {"a.demo": SOURCE}, reg)
    old = SOURCE.encode()

    prepared, refusal = tx_commit.prepare_commit(left, [_plan(old, new)], pack_registry=reg)
    assert refusal is None and prepared is not None
    with left.store.writer_lock:
        manual = tx_commit.execute_commit(left, prepared, apply=True)
    direct = tx_commit.commit_plan(right, [_plan(old, new)], apply=True, pack_registry=reg)

    assert set(manual) == set(direct)
    assert manual["ok"] is True and manual["applied"] is True
    assert manual["diff"] == direct["diff"]
    assert manual["affected"] == direct["affected"]
    assert manual["new_revisions"] == direct["new_revisions"]
    assert manual["bytes_changed"] == direct["bytes_changed"]
    assert manual["batch_id"] and direct["batch_id"]
    assert manual["batch_id"] != direct["batch_id"]
    assert (left.root / "a.demo").read_bytes() == new

    # Preview through the same seam matches the direct preview exactly.
    prepared, _ = tx_commit.prepare_commit(right, [_plan(new, old)], pack_registry=reg)
    assert prepared is not None
    with right.store.writer_lock:
        preview = tx_commit.execute_commit(right, prepared, apply=False)
    assert preview == tx_commit.commit_plan(right, [_plan(new, old)], pack_registry=reg)


def test_prepare_commit_refusals_return_envelopes(tmp_path, monkeypatch):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SOURCE}, reg)
    old = SOURCE.encode()

    bad_syntax = _plan(old, b"def foo():\n    !ERROR\n")
    prepared, refusal = tx_commit.prepare_commit(repo, [bad_syntax], pack_registry=reg)
    assert prepared is None and refusal is not None
    assert refusal["ok"] is False
    assert refusal["error"]["code"] == "syntax_rejected"
    assert refusal == tx_commit.commit_plan(repo, [bad_syntax], pack_registry=reg)

    monkeypatch.setattr(
        checks,
        "check_repo",
        lambda *_args, **_kwargs: {"ok": False, "reason": "lint failed"},
    )
    edit = _plan(old, b"def foo():\n    return 2\n")
    prepared, refusal = tx_commit.prepare_commit(
        repo, [edit], check=True, pack_registry=reg
    )
    assert prepared is None and refusal is not None
    assert refusal["error"]["code"] == "check_failed"
    assert refusal["check"] == {"ok": False, "reason": "lint failed"}
    assert refusal == tx_commit.commit_plan(
        repo, [edit], check=True, apply=True, pack_registry=reg
    )
    assert (repo.root / "a.demo").read_bytes() == old
