import json
import sqlite3

import pytest

from zhao import container_check, read, rename, write
from zhao.journal import open_repo_journal, repo_journal_path


@pytest.mark.parametrize("apply", [
    lambda repo: write.apply_replace_body(repo, "module.py", "fn", "return 2", check=True),
    lambda repo: write.apply_insert_adjacent(repo, "module.py", "fn", "after",
                                             "def second():\n    return 2", check=True),
    lambda repo: write.apply_delete(repo, "module.py", "fn", check=True),
    lambda repo: write.apply_text_edit(repo, "module.py", "return 1", "return 2", check=True),
    lambda repo: write.apply_batch(repo, "module.py",
                                   [{"op": "text_edit", "find": "return 1", "replace": "return 2"}],
                                   check=True),
    lambda repo: rename.apply_rename(repo, "module.py", "fn", "second", check=True),
])
@pytest.mark.parametrize("passed", [False, True])
def test_checked_apply_uses_proposal_before_writing_and_records_digest(
    build_indexed, monkeypatch, apply, passed
):
    before = b"def fn():\n    return 1\n"
    indexed = build_indexed({"module.py": before})
    repo = read.Repo(indexed.g, indexed.repo)
    target = repo.root / "module.py"
    journal = repo_journal_path(indexed.store)
    digests = {"python:latest": "python@sha256:test"}
    proposed = {}

    def check(root, paths, post_edit):
        assert root == repo.root
        assert set(paths) == {"module.py"}
        assert target.read_bytes() == before
        assert not journal.exists()
        proposed.update(post_edit)
        assert proposed["module.py"] != before
        return container_check.CheckResult(passed, [
            container_check.ImageCheck("python:latest", digests["python:latest"], 0 if passed else 1)
        ])

    monkeypatch.setattr(container_check, "check_repo", check)
    result = apply(repo)
    assert result.check.digests == digests
    assert result.applied is passed
    if passed:
        assert target.read_bytes() == proposed["module.py"]
        with sqlite3.connect(journal) as conn:
            rows = conn.execute("SELECT check_digests FROM undo_entries").fetchall()
        assert [json.loads(row[0]) for row in rows] == [digests]
    else:
        assert result.error_code == "check_failed"
        assert target.read_bytes() == before
        assert not journal.exists()


@pytest.mark.parametrize("remove", [False, True])
def test_apply_still_refuses_an_external_edit_during_the_check(build_indexed, monkeypatch, remove):
    indexed = build_indexed({"module.py": b"def fn():\n    return 1\n"})
    repo = read.Repo(indexed.g, indexed.repo)
    target = repo.root / "module.py"
    external = b"def fn():\n    return 3\n"

    def check(*args):
        if remove:
            target.unlink()
        else:
            target.write_bytes(external)
        return container_check.CheckResult(True)

    monkeypatch.setattr(container_check, "check_repo", check)
    result = write.apply_replace_body(repo, "module.py", "fn", "return 2", check=True)

    assert not result.applied and result.error_code == "stale_revision"
    assert result.check.ok
    if remove:
        assert not target.exists()
    else:
        assert target.read_bytes() == external
    assert not repo_journal_path(indexed.store).exists()


def test_checked_rename_detects_an_edit_to_the_identifier_during_the_check(build_indexed, monkeypatch):
    indexed = build_indexed({"module.py": b"def fn():\n    return 1\n"})
    repo = read.Repo(indexed.g, indexed.repo)
    target = repo.root / "module.py"
    external = b"def zz():\n    return 1\n"

    def check(*args):
        target.write_bytes(external)
        return container_check.CheckResult(True)

    monkeypatch.setattr(container_check, "check_repo", check)
    result = rename.apply_rename(repo, "module.py", "fn", "second", check=True)

    assert not result.applied and result.error_code == "stale_revision"
    assert target.read_bytes() == external
    assert not repo_journal_path(indexed.store).exists()


def test_preexisting_undo_entries_survive_adding_check_digests(tmp_path):
    store = tmp_path / "store"
    journal_path = repo_journal_path(store)
    journal_path.parent.mkdir()
    with sqlite3.connect(journal_path) as conn:
        conn.execute(
            "CREATE TABLE undo_entries (id INTEGER PRIMARY KEY, batch_id TEXT, path TEXT, "
            "pre_image BLOB, pre_revision TEXT, post_revision TEXT, recorded_at INTEGER)"
        )
        conn.execute("INSERT INTO undo_entries VALUES (1, 'old', 'mod.py', ?, 'a', 'b', 0)",
                     (b"saved pre-image",))
    journal = open_repo_journal(store)
    try:
        assert journal.conn.execute(
            "SELECT batch_id, pre_image, check_digests FROM undo_entries"
        ).fetchall() == [("old", b"saved pre-image", None)]
    finally:
        journal.conn.close()
