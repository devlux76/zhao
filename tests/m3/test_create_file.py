"""create_file: a NEW file goes through the journal (preview, apply, undo, recover)."""

from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)

from zhao.journal import ABSENT, open_repo_journal, record, recover, undo_batch, undo_last
from zhao.read import indexed_outline
from zhao.write import _store_file
from zhao.write_create import apply_create_file, preview_create_file

MOD = "def helper(x):\n    return x + 1\n"


def _repo(build_indexed_repo):
    return build_indexed_repo({"a.py": b"def a():\n    return 1\n"})


def test_preview_never_writes_and_apply_creates_and_indexes(build_indexed_repo):
    repo = _repo(build_indexed_repo)
    preview = preview_create_file(repo, "pkg/new_mod.py", MOD)
    assert preview.ok and "+def helper(x):" in preview.diff
    assert not (repo.root / "pkg").exists()

    res = apply_create_file(repo, "pkg/new_mod.py", MOD)
    assert res.applied and res.batch_id
    assert (repo.root / "pkg/new_mod.py").read_text() == MOD
    _rev, syms = indexed_outline(repo, "pkg/new_mod.py")
    assert [s["name_path"] for s in syms] == ["helper"]


def test_undo_deletes_the_created_file(build_indexed_repo):
    repo = _repo(build_indexed_repo)
    res = apply_create_file(repo, "b.py", MOD)
    j = open_repo_journal(_store_file(repo))
    try:
        assert undo_batch(j, repo, res.batch_id).ok
    finally:
        j.conn.close()
    assert not (repo.root / "b.py").exists()
    assert indexed_outline(repo, "b.py")[1] == []

    apply_create_file(repo, "NOTES.md", "# notes\n")
    j = open_repo_journal(_store_file(repo))
    try:
        assert undo_last(j, repo, "NOTES.md").ok
    finally:
        j.conn.close()
    assert not (repo.root / "NOTES.md").exists()


def test_refusals(build_indexed_repo):
    repo = _repo(build_indexed_repo)
    assert preview_create_file(repo, "a.py", MOD).error_code == "collision"
    assert preview_create_file(repo, "a.py/x.py", MOD).error_code == "collision"
    assert preview_create_file(repo, ".git/config", "x").error_code == "unindexed_file"
    assert preview_create_file(repo, ".", "x").error_code == "invalid_path"
    bad = preview_create_file(repo, "bad.py", "def broken(:\n")
    assert bad.error_code == "syntax_rejected" and bad.detail
    assert not apply_create_file(repo, "bad.py", "def broken(:\n").applied
    assert not (repo.root / "bad.py").exists()


def test_apply_never_clobbers_a_file_that_appeared(build_indexed_repo, monkeypatch):
    repo = _repo(build_indexed_repo)
    import zhao.write_create as wc

    real = wc._occupied
    calls = {"n": 0}

    def racing(target):
        calls["n"] += 1
        if calls["n"] == 2:  # after the preview gate, before the write
            target.write_text("someone else\n")
            return False
        return real(target)

    monkeypatch.setattr(wc, "_occupied", racing)
    res = apply_create_file(repo, "race.py", MOD)
    assert not res.applied and res.error_code == "collision"
    assert (repo.root / "race.py").read_text() == "someone else\n"


def test_recover_drops_a_create_that_never_landed(build_indexed_repo):
    repo = _repo(build_indexed_repo)
    j = open_repo_journal(_store_file(repo))
    try:
        record(j, "deadbeef", "ghost.py", b"", ABSENT, "0" * 64)
    finally:
        j.conn.close()
    recover(repo)
    j = open_repo_journal(_store_file(repo))
    try:
        rows = j.conn.execute("SELECT 1 FROM undo_entries WHERE batch_id = 'deadbeef'").fetchall()
    finally:
        j.conn.close()
    assert rows == []
