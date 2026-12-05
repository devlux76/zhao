"""Read sets for rename/delete and undo recorded in commit history."""

from __future__ import annotations

import threading

from zhao import committer, indexer, mcp_server, rename, tx, tx_commit

from tests.core.test_rename import RenameDemoPack, _reg, _setup
from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry

SOURCE = "def foo():\n    return 1\n"
B_SRC = "def bar():\n    return 2\n"
B_CALLER = "def bar():\n    call(foo)\n    return 2\n"


def _racing(real, repo, reg, path, pre, post):
    """Wrap a planner so a concurrent commit lands after it has planned."""

    def wrapper(*args, **kwargs):
        out = real(*args, **kwargs)
        # Commit from another thread: the planner may be running inside a read view.
        done: dict = {}
        t = threading.Thread(
            target=lambda: done.update(
                tx_commit.commit_plan(
                    repo,
                    [tx_commit.PlannedWrite(path=path, pre_image=pre, post_image=post)],
                    apply=True,
                    pack_registry=reg,
                )
            )
        )
        t.start()
        t.join(10)
        assert done.get("applied") is True, done
        return out

    return wrapper


def test_rename_refused_when_new_caller_lands_during_planning(tmp_path, monkeypatch):
    reg = _reg(RenameDemoPack())
    repo = _setup(tmp_path, {"a.rpack": "def foo(): return 1\n", "b.rpack": "def bar(): return 2\n"}, reg)
    monkeypatch.setattr(
        rename, "_plan_rename",
        _racing(rename._plan_rename, repo, reg, "b.rpack", b"def bar(): return 2\n", b"def bar(): call(foo)\n"),
    )
    res = rename.apply_rename(repo, "a.rpack", "foo", "baz", pack_registry=reg)
    assert res["ok"] is False and res["applied"] is False
    assert res["error"]["code"] == "stale_revision"
    assert res["error"]["reason"] == "read_set_changed"
    assert "foo" in res["error"]["names"]
    assert (repo.root / "a.rpack").read_bytes() == b"def foo(): return 1\n"


def test_rename_refused_when_reindex_lands_in_commit_gap(tmp_path, monkeypatch):
    # A reindex (not a commit) publishes a new caller after the rename was planned. It leaves
    # no commit record, so only the plan's epoch can catch it inside the locked commit.
    reg = _reg(RenameDemoPack())
    repo = _setup(tmp_path, {"a.rpack": "def foo(): return 1\n", "b.rpack": "def bar(): return 2\n"}, reg)
    real_prepare = tx_commit.prepare_commit

    def caller_then_reindex(*args, **kwargs):
        (repo.root / "b.rpack").write_bytes(b"def bar(): call(foo)\n")
        indexer.index_repo(repo.root, repo.store, pack_registry=reg)
        return real_prepare(*args, **kwargs)

    monkeypatch.setattr(tx_commit, "prepare_commit", caller_then_reindex)
    res = rename.apply_rename(repo, "a.rpack", "foo", "baz", pack_registry=reg)
    assert res["ok"] is False and res["applied"] is False
    assert res["error"]["code"] == "stale_revision"
    assert res["error"]["reason"] == "history_truncated"
    assert (repo.root / "a.rpack").read_bytes() == b"def foo(): return 1\n"


def test_rename_applies_when_concurrent_commit_touches_no_read_name(tmp_path, monkeypatch):
    reg = _reg(RenameDemoPack())
    repo = _setup(tmp_path, {"a.rpack": "def foo(): return 1\n", "b.rpack": "def bar(): return 2\n"}, reg)
    monkeypatch.setattr(
        rename, "_plan_rename",
        _racing(rename._plan_rename, repo, reg, "b.rpack", b"def bar(): return 2\n", b"def bar(): return 3\n"),
    )
    res = rename.apply_rename(repo, "a.rpack", "foo", "baz", pack_registry=reg)
    assert res["ok"] is True and res["applied"] is True
    assert (repo.root / "a.rpack").read_bytes() == b"def baz(): return 1\n"


def test_delete_without_force_refused_when_new_caller_lands_during_planning(tmp_path, monkeypatch):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SOURCE, "b.demo": B_SRC}, reg)
    monkeypatch.setattr(
        tx, "_plan_delete_splices",
        _racing(tx._plan_delete_splices, repo, reg, "b.demo", B_SRC.encode(), B_CALLER.encode()),
    )
    res = tx.delete(repo, "a.demo", "foo", force=False, apply=True, pack_registry=reg)
    assert res["ok"] is False and res["applied"] is False
    assert res["error"]["reason"] == "read_set_changed"
    assert "foo" in res["error"]["names"]
    assert (repo.root / "a.demo").read_bytes() == SOURCE.encode()


def test_apply_batch_delete_refused_when_new_caller_lands_during_planning(tmp_path, monkeypatch):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SOURCE, "b.demo": B_SRC}, reg)
    monkeypatch.setattr(
        tx, "_plan_delete_splices",
        _racing(tx._plan_delete_splices, repo, reg, "b.demo", B_SRC.encode(), B_CALLER.encode()),
    )
    res = tx.apply_batch(
        repo,
        [{"op": "delete", "path": "a.demo", "name_path": "foo", "force": False}],
        apply=True,
        pack_registry=reg,
    )
    assert res["ok"] is False and res["applied"] is False
    assert res["error"]["code"] == "stale_revision"
    assert res["error"]["reason"] == "read_set_changed"
    assert "foo" in res["error"]["names"]
    assert (repo.root / "a.demo").read_bytes() == SOURCE.encode()


def test_undo_is_recorded_in_commit_history(tmp_path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SOURCE}, reg)
    edit = tx.text_edit(repo, "a.demo", "return 1", "return 2", apply=True, pack_registry=reg)
    assert edit["applied"] is True
    hist = committer.committer_for(repo.store).history
    before = len(hist)
    out = mcp_server._undo(repo, "a.demo", None, True)
    assert out["ok"] is True
    assert (repo.root / "a.demo").read_bytes() == SOURCE.encode()
    assert len(hist) == before + 1
    rec = hist[-1]
    assert rec.paths == frozenset({"a.demo"})
    assert rec.gen == repo.store._gen
