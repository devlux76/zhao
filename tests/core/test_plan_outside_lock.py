"""Write tools plan inside a read view and commit under the writer lock only."""

from __future__ import annotations

import threading
from pathlib import Path

from zhao import tx, tx_commit

from tests.core.test_tx_and_checks import TxDemoPack, _activate, _empty_registry, _registry

DEMO_SRC = "def foo():\n    return 1\n"


def test_previews_do_not_wait_for_writer_lock(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": DEMO_SRC}, reg)
    holder_ready = threading.Event()
    release = threading.Event()

    def hold_writer_lock() -> None:
        with repo.store.writer_lock:
            holder_ready.set()
            release.wait(10)

    holder = threading.Thread(target=hold_writer_lock, daemon=True)
    holder.start()
    assert holder_ready.wait(5)
    results: dict[str, dict] = {}

    def preview() -> None:
        results["text"] = tx.text_edit(
            repo, "a.demo", "return 1", "return 2", apply=False, pack_registry=reg
        )
        results["body"] = tx.replace_body(
            repo, "a.demo", "foo", "    return 2", apply=False, pack_registry=reg
        )

    worker = threading.Thread(target=preview, daemon=True)
    worker.start()
    try:
        worker.join(2.0)
        assert not worker.is_alive(), "preview blocked on the writer lock"
        assert results["text"]["ok"] is True and results["text"]["applied"] is False
        assert results["body"]["ok"] is True and results["body"]["applied"] is False
    finally:
        release.set()
        worker.join(5)
        holder.join(5)
        repo.close()
    assert (tmp_path / "repo" / "a.demo").read_text() == DEMO_SRC


def test_plan_refused_stale_when_file_changed_after_planning(tmp_path: Path, monkeypatch):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"a.txt": "one two\n"}, reg)
    real_commit = tx_commit.commit_plan
    raced = {"done": False}

    def racing_commit(repo_, plans, **kwargs):
        # A concurrent commit lands between planning and the plan's own commit.
        if kwargs.get("apply") and not raced["done"]:
            raced["done"] = True
            real_commit(
                repo_,
                [tx_commit.PlannedWrite(path="a.txt", pre_image=b"one two\n", post_image=b"one 2\n")],
                apply=True,
                pack_registry=reg,
            )
        return real_commit(repo_, plans, **kwargs)

    monkeypatch.setattr(tx_commit, "commit_plan", racing_commit)
    try:
        res = tx.text_edit(repo, "a.txt", "two", "TWO", apply=True, pack_registry=reg)
        assert raced["done"] is True
        assert res["ok"] is False
        assert res["error"]["code"] == "stale_revision"
        assert (repo.root / "a.txt").read_text() == "one 2\n"
    finally:
        repo.close()
