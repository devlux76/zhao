"""write.py apply + journal.py undo — docs/specs/m2-tests.md §2 (m2.md
§3.1–3.2, §4 invariants).

Red-first: zhao.write / zhao.journal do not exist yet; this module
fails collection with ImportError until M2.1 lands.

Shape assumptions (flagged in the tester report):
- UndoResult: m2.md §3.2 names it and says it returns the restored revision
  but pins no fields. Simplest resolution tested here: ok: bool,
  revision: str | None, error_code: str | None — mirroring SpliceResult's
  ok/error_code convention.
- No-history undo uses unknown_target: the only §3.1 taxonomy code that
  fits, and m2-tests §2 explicitly allows "unknown_target / no-history".
- ApplyResult on refusal carries applied=False + error_code (the preview
  error, per "If not ok: NO mutation, return the error").
- Journal location: <store>/journal.db with the store directory discovered
  under the caller-provided state dir (m2.conftest.journal_dir).
"""

import hashlib
import os

from zhao.journal import open_journal, record, undo_last
from zhao.read import outline, status, uses, where
from zhao.write import apply_replace_body, file_revision, preview_replace_body
from m1.conftest import live_definitions
from m2.conftest import ARITH_BYTES, journal_dir, journal_entries

# +4 bytes vs "return a + b": every later range in arith.py shifts, so a
# stale graph is detectable (m2-tests §2 "apply reindexes").
NEW_CODE = "return a - b - 1"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _expected_new() -> bytes:
    (_s, _e, bs, be) = live_definitions(ARITH_BYTES)["add"][0]
    return ARITH_BYTES[:bs] + NEW_CODE.encode("utf-8") + ARITH_BYTES[be:]


def _outline_ranges(r, path: str) -> dict:
    return {
        s["name_path"]: (s["start_byte"], s["end_byte"], s["body_start"], s["body_end"])
        for s in outline(r, path)
    }


def _oracle_ranges(source: bytes) -> dict:
    return {np: ranges[0] for np, ranges in live_definitions(source).items()}


def test_apply_writes_bytes_and_revision(repo):
    target = repo.root / "arith.py"
    expected = _expected_new()
    p = preview_replace_body(repo, "arith.py", "add", NEW_CODE)

    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE)

    assert res.applied is True
    assert target.read_bytes() == expected
    assert res.new_revision == _sha(expected)
    assert isinstance(res.batch_id, str) and res.batch_id
    assert res.validation.ok is True
    # the preview is a promise (edit-engine §6): identical validation/diff
    assert res.diff == p.diff
    assert res.bytes_changed == p.bytes_changed


def test_apply_reindexes_where_uses(repo):
    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE)
    assert res.applied is True

    new = (repo.root / "arith.py").read_bytes()
    # symbol ranges updated to the live tree of the NEW bytes
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(new)
    (w,) = where(repo, "add")
    assert (w["body_start"], w["body_end"]) == live_definitions(new)["add"][0][2:]
    # cross-file USES survived the reindex (caller.py imports add)
    hits = uses(repo, "add")
    assert {(h["file"], h["in_symbol"]) for h in hits} == {("caller.py", "use_add")}
    assert status(repo)["stale"] == []


def test_broken_never_applies(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = apply_replace_body(repo, "arith.py", "add", "return +")

    assert res.applied is False
    assert res.error_code == "syntax_rejected"
    assert target.read_bytes() == pre  # I5: disk UNCHANGED
    assert journal_entries(state_dir) == 0  # no journal entry


def test_stale_never_applies(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE, revision="0" * 64)

    assert res.applied is False
    assert res.error_code == "stale_revision"
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 0


def test_apply_atomic_tmp_rename(repo, tmp_path):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    # hard link keeps the ORIGINAL inode alive: tmp+rename replaces the
    # directory entry, so the link must still hold the pre-image afterwards.
    # An in-place write would mutate it (and could expose a partial file).
    link = tmp_path / "pre_image.lnk"
    os.link(target, link)
    entries = sorted(p.name for p in repo.root.iterdir())

    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE)

    assert res.applied is True
    assert target.read_bytes() == _expected_new()  # final == expected
    assert link.read_bytes() == pre  # original inode never written in place
    assert sorted(p.name for p in repo.root.iterdir()) == entries  # no tmp leftovers


def test_undo_restores_and_reindexes(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE)
    assert res.applied is True

    j = open_journal(journal_dir(repo, state_dir))
    undo = undo_last(j, repo, "arith.py")

    assert undo.ok is True
    assert undo.error_code is None
    assert undo.revision == _sha(pre)
    assert target.read_bytes() == pre
    assert file_revision(repo, "arith.py") == _sha(pre)
    # graph reindexed back to the pre-image ranges
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(pre)
    assert status(repo)["stale"] == []


def test_undo_refuses_changed_since(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE)
    assert res.applied is True
    external = pre + b"\n# external edit\n"
    target.write_bytes(external)  # changed since the batch

    j = open_journal(journal_dir(repo, state_dir))
    undo = undo_last(j, repo, "arith.py")

    assert undo.ok is False
    assert undo.error_code == "stale_revision"
    assert target.read_bytes() == external  # undo did not touch it


def test_undo_no_history_structured(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    j = open_journal(journal_dir(repo, state_dir))  # fresh: no batch recorded
    undo = undo_last(j, repo, "arith.py")

    assert undo.ok is False
    assert undo.error_code == "unknown_target"  # structured, not prose-only
    assert target.read_bytes() == pre


def test_sequential_undo_most_recent(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    r1 = apply_replace_body(repo, "arith.py", "add", "return a - b")
    assert r1.applied is True
    mid = target.read_bytes()
    assert mid != pre
    r2 = apply_replace_body(repo, "arith.py", "add", "return a * b")
    assert r2.applied is True
    assert target.read_bytes() != mid

    j = open_journal(journal_dir(repo, state_dir))
    undo = undo_last(j, repo, "arith.py")

    assert undo.ok is True
    assert target.read_bytes() == mid  # undoes the MOST RECENT only
    assert undo.revision == _sha(mid)


def test_journal_open_record_undo_manual(tmp_path, build_indexed_repo):
    """journal.py API in isolation (m2.md §3.2), independent of write.py."""
    v1 = b"def f():\n    return 1\n"
    v2 = b"def f():\n    return 2\n"
    r = build_indexed_repo({"m.py": v1})
    store = tmp_path / "jstore"
    store.mkdir()

    j = open_journal(store)
    assert (store / "journal.db").exists()  # §3.2: <store>/journal.db
    record(j, "b_manual", "m.py", v1, _sha(v1), _sha(v2))
    assert journal_entries(store) == 1
    (r.root / "m.py").write_bytes(v2)  # disk now at the batch post-image

    undo = undo_last(j, r, "m.py")

    assert undo.ok is True
    assert undo.revision == _sha(v1)
    assert (r.root / "m.py").read_bytes() == v1
    assert _outline_ranges(r, "m.py") == _oracle_ranges(v1)  # reindexed


def test_apply_identical_bytes_neither_journals_nor_rewrites(build_indexed_repo, tmp_path):
    """Bug 914582b review: an apply whose preview is byte-identical is a true
    no-op: no journal entry and no tmp+rename (the inode stays)."""
    src = b"def add(a, b):\n    x = a\n      \n    return x + b\n"
    r = build_indexed_repo({"calc.py": src}, name="noop-apply")
    before_ino = os.stat(r.root / "calc.py").st_ino
    before_journal = journal_entries(tmp_path)

    res = apply_replace_body(r, "calc.py", "add", "x = a\n  \nreturn x + b")

    assert res.applied is True
    assert res.batch_id is None
    assert res.bytes_changed == 0
    assert (r.root / "calc.py").read_bytes() == src
    assert os.stat(r.root / "calc.py").st_ino == before_ino
    assert journal_entries(tmp_path) == before_journal
