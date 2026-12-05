"""Committer: commit history, read-set conflict checks, and names_for."""

from __future__ import annotations

from zhao import committer, tx_commit
from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry

SOURCE = "def foo():\n    return 1\n"


def _plan(old: bytes, new: bytes) -> tx_commit.PlannedWrite:
    return tx_commit.PlannedWrite(path="a.demo", pre_image=old, post_image=new)


def _rec(gen: int, paths=(), names=(), batch: str | None = "b") -> committer.CommitRecord:
    return committer.CommitRecord(gen, batch, frozenset(paths), frozenset(names))


def test_conflicts_none_without_base_gen():
    c = committer.Committer()
    c.record(_rec(1, paths={"a.demo"}, names={"foo"}))
    assert c.conflicts(None, {"a.demo"}, {"foo"}) is None


def test_conflicts_path_overlap():
    c = committer.Committer()
    c.record(_rec(2, paths={"a.demo"}, batch="x"))
    assert c.conflicts(1, {"a.demo"}, set()) == {
        "reason": "read_set_changed",
        "batch_id": "x",
        "paths": ["a.demo"],
        "names": [],
    }
    assert c.conflicts(1, {"c.demo"}, set()) is None


def test_conflicts_name_overlap():
    c = committer.Committer()
    c.record(_rec(2, paths={"b.demo"}, names={"foo", "bar"}, batch="y"))
    assert c.conflicts(1, {"a.demo"}, {"foo", "baz"}) == {
        "reason": "read_set_changed",
        "batch_id": "y",
        "paths": [],
        "names": ["foo"],
    }
    assert c.conflicts(1, {"a.demo"}, {"baz"}) is None


def test_record_at_or_below_base_gen_ignored():
    c = committer.Committer()
    c.record(_rec(3, paths={"a.demo"}, names={"foo"}))
    assert c.conflicts(3, {"a.demo"}, {"foo"}) is None


def test_history_truncated(monkeypatch):
    monkeypatch.setenv("ZHAO_COMMIT_HISTORY", "2")
    c = committer.Committer()
    assert c.history.maxlen == 2
    for gen in (5, 6, 7):
        c.record(_rec(gen, paths={"other.demo"}))
    assert c.conflicts(1, {"a.demo"}, set()) == {"reason": "history_truncated"}
    # oldest retained gen is 6, so base_gen 5 is fully covered
    assert c.conflicts(5, {"a.demo"}, set()) is None


def test_names_for_returns_symbol_leaves_and_ref_targets(tmp_path):
    reg = _registry(TxDemoPack())
    repo = _activate(
        tmp_path, {"a.demo": SOURCE, "b.demo": "def bar():\n    call(foo)\n"}, reg
    )
    assert committer.names_for(repo.store, ["b.demo"]) == frozenset({"bar", "foo"})
    assert committer.names_for(repo.store, ["a.demo"]) == frozenset({"foo"})
    assert committer.names_for(repo.store, []) == frozenset()


def test_stale_plan_refused_when_read_name_gets_new_caller(tmp_path):
    reg = _registry(TxDemoPack())
    repo = _activate(
        tmp_path, {"a.demo": SOURCE, "b.demo": "def bar():\n    return 1\n"}, reg
    )
    base = repo.store._gen
    old = (repo.root / "a.demo").read_bytes()
    new = b"def foo():\n    return 2\n"
    prepared, refusal = tx_commit.prepare_commit(
        repo,
        [_plan(old, new)],
        pack_registry=reg,
        base_gen=base,
        read_names=["foo"],
    )
    assert refusal is None and prepared is not None
    other = tx_commit.commit_plan(
        repo,
        [
            tx_commit.PlannedWrite(
                path="b.demo",
                pre_image=b"def bar():\n    return 1\n",
                post_image=b"def bar():\n    call(foo)\n    return 1\n",
            )
        ],
        apply=True,
        pack_registry=reg,
    )
    assert other["applied"] is True
    with repo.store.writer_lock:
        res = tx_commit.execute_commit(repo, prepared, apply=True)
    assert res["ok"] is False and res["applied"] is False
    err = res["error"]
    assert err["code"] == "stale_revision"
    assert err["reason"] == "read_set_changed"
    assert err["batch_id"] == other["batch_id"]
    assert err["names"] == ["foo"]
    assert (repo.root / "a.demo").read_bytes() == old


def test_stale_plan_applies_when_other_commit_touches_no_read_name(tmp_path):
    reg = _registry(TxDemoPack())
    repo = _activate(
        tmp_path, {"a.demo": SOURCE, "b.demo": "def bar():\n    return 1\n"}, reg
    )
    base = repo.store._gen
    old = (repo.root / "a.demo").read_bytes()
    new = b"def foo():\n    return 2\n"
    prepared, refusal = tx_commit.prepare_commit(
        repo,
        [_plan(old, new)],
        pack_registry=reg,
        base_gen=base,
        read_names=["foo"],
    )
    assert refusal is None and prepared is not None
    other = tx_commit.commit_plan(
        repo,
        [
            tx_commit.PlannedWrite(
                path="b.demo",
                pre_image=b"def bar():\n    return 1\n",
                post_image=b"def bar():\n    return 2\n",
            )
        ],
        apply=True,
        pack_registry=reg,
    )
    assert other["applied"] is True
    with repo.store.writer_lock:
        res = tx_commit.execute_commit(repo, prepared, apply=True)
    assert res["ok"] is True and res["applied"] is True
    assert (repo.root / "a.demo").read_bytes() == new


def test_applied_commit_records_one_commit_record(tmp_path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SOURCE}, reg)
    hist = committer.committer_for(repo.store).history
    old = SOURCE.encode()
    new = b"def foo():\n    return 2\n"
    before = len(hist)
    preview = tx_commit.commit_plan(repo, [_plan(old, new)], apply=False, pack_registry=reg)
    assert preview["applied"] is False
    assert len(hist) == before
    res = tx_commit.commit_plan(repo, [_plan(old, new)], apply=True, pack_registry=reg)
    assert res["applied"] is True
    assert len(hist) == before + 1
    rec = hist[-1]
    assert rec.gen == repo.store._gen
    assert rec.batch_id == res["batch_id"]
    assert rec.paths == frozenset({"a.demo"})
    assert "foo" in rec.names


def test_reindex_failure_still_records_commit(tmp_path, monkeypatch):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": SOURCE}, reg)
    hist = committer.committer_for(repo.store).history
    gen0 = repo.store._gen
    before = len(hist)

    def boom(*args, **kwargs):
        raise RuntimeError("reindex exploded")

    monkeypatch.setattr(tx_commit.indexer, "index_paths", boom)
    old = SOURCE.encode()
    res = tx_commit.commit_plan(
        repo, [_plan(old, b"def foo():\n    return 3\n")], apply=True, pack_registry=reg
    )
    assert res["error"]["code"] == "reindex_failed"
    assert repo.store._gen > gen0
    assert len(hist) == before + 1
    rec = hist[-1]
    assert rec.gen == repo.store._gen
    assert rec.paths == frozenset({"a.demo"})
    assert "foo" in rec.names
    assert committer.committer_for(repo.store).conflicts(gen0, {"a.demo"}, set()) is not None


def test_history_size_env(monkeypatch):
    monkeypatch.setenv("ZHAO_COMMIT_HISTORY", "bogus")
    assert committer.history_size() == 4096
    monkeypatch.setenv("ZHAO_COMMIT_HISTORY", "0")
    assert committer.history_size() == 4096
    monkeypatch.setenv("ZHAO_COMMIT_HISTORY", "7")
    assert committer.history_size() == 7
