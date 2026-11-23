"""M3.2 single-file toolset — insert_adjacent / delete / text_edit
(docs/specs/m3-tests.md §2 rows 1–6; m3.md §3.2 incl. resolved shapes).

Red-first: the op functions do not exist yet; collection fails with
ImportError until M3.2 lands. Ground truth: fixture bytes + the independent
m1 live-tree oracle, never the implementation. The m2 write corpus
(arith.py / caller.py) is reused via m2.conftest; callers are built by
caller.py's resolved import of add.

Shared helpers/constants: m3.write_ops_util. Batch + cross-tool gate cases:
test_batch.py (split for the repository's <=500-line rule; test bodies
unchanged from the tester's red suite).
"""

import pytest

from glyphon.journal import open_journal, undo_last
from glyphon.read import outline, status, uses
from glyphon.write import (
    ApplyResult,
    SpliceResult,
    apply_delete,
    apply_insert_adjacent,
    apply_text_edit,
    file_revision,
    preview_delete,
    preview_insert_adjacent,
    preview_text_edit,
)
from m1.conftest import live_definitions, state_dir  # noqa: F401 (fixture)
from m2.conftest import (  # noqa: F401 (imported fixtures)
    ARITH_BYTES,
    journal_dir,
    journal_entries,
    repo,
    write_proj,
)
from m3.write_ops_util import (
    MUL_CODE,
    _def_bytes,
    _occurrences,
    _oracle_ranges,
    _outline_ranges,
    _sha,
)


# --- insert_adjacent (m3-tests §2 rows 1–2) ---------------------------------


@pytest.mark.parametrize("position", ["before", "after"])
def test_insert_adjacent_preview_no_mutation(repo, position):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = preview_insert_adjacent(
        repo, path="arith.py", name_path="add", position=position, code=MUL_CODE
    )

    assert isinstance(res, SpliceResult)
    assert res.ok is True
    assert res.error_code is None
    assert res.validation.ok is True
    assert res.validation.errors == []
    assert res.diff.strip() and "@@" in res.diff
    assert res.bytes_changed > 0
    defs = live_definitions(res.new_source)
    # new symbol present at the SAME (module) scope: bare name_path
    assert "mul" in defs and len(defs["mul"]) == 1
    add_s, add_e, _, _ = defs["add"][0]
    mul_s, mul_e, _, _ = defs["mul"][0]
    if position == "before":
        assert mul_e <= add_s  # order: mul, then add
    else:
        assert add_e <= mul_s  # order: add, then mul
    # neighbors survive byte-for-byte (insertion never rewrites them)
    assert _def_bytes(ARITH_BYTES, "add") in res.new_source
    assert _def_bytes(ARITH_BYTES, "sub") in res.new_source
    assert target.read_bytes() == pre  # NO mutation on disk


@pytest.mark.parametrize("position", ["before", "after"])
def test_insert_adjacent_apply_order_journal_reindex(repo, state_dir, position):
    target = repo.root / "arith.py"
    p = preview_insert_adjacent(
        repo, path="arith.py", name_path="add", position=position, code=MUL_CODE
    )
    assert p.ok is True

    res = apply_insert_adjacent(
        repo, path="arith.py", name_path="add", position=position, code=MUL_CODE
    )

    assert isinstance(res, ApplyResult)
    assert res.applied is True
    assert isinstance(res.batch_id, str) and res.batch_id
    assert target.read_bytes() == p.new_source
    assert res.new_revision == _sha(p.new_source)
    assert journal_entries(state_dir) == 1  # journaled
    # reindexed: stored ranges == live tree of the NEW bytes, mul included
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(p.new_source)
    assert any(s["name_path"] == "mul" for s in outline(repo, "arith.py"))
    # resolution preservation (m3.md §4): cross-file USES survived
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }
    assert status(repo)["stale"] == []


@pytest.mark.parametrize("position", ["before", "after"])
def test_insert_adjacent_undo_restores(repo, state_dir, position):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    res = apply_insert_adjacent(
        repo, path="arith.py", name_path="add", position=position, code=MUL_CODE
    )
    assert res.applied is True

    j = open_journal(journal_dir(repo, state_dir))
    undo = undo_last(j, repo, "arith.py")

    assert undo.ok is True
    assert undo.revision == _sha(pre)
    assert target.read_bytes() == pre
    assert file_revision(repo, "arith.py") == _sha(pre)
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(pre)
    assert journal_entries(state_dir) == 0  # entry popped
    assert status(repo)["stale"] == []


@pytest.mark.parametrize(
    "position, code",
    [
        ("after", "def sub(a, b):\n    return a * b\n"),  # existing neighbor
        ("before", "def add(a, b):\n    return 0\n"),  # the target itself
    ],
)
def test_insert_collision_refuses_preview_and_apply(repo, state_dir, position, code):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    p = preview_insert_adjacent(
        repo, path="arith.py", name_path="add", position=position, code=code
    )
    a = apply_insert_adjacent(
        repo, path="arith.py", name_path="add", position=position, code=code
    )

    assert p.ok is False
    assert p.error_code == "collision"
    assert a.applied is False
    assert a.error_code == "collision"
    assert target.read_bytes() == pre  # no mutation
    assert journal_entries(state_dir) == 0


def test_insert_same_name_other_scope_not_collision(repo):
    # pkg/core.py defines Calc/double (method scope). A NEW module-level
    # `double` is a different name_path at module scope => no collision
    # (m3.md §3.2: "existing name_path at THAT scope").
    target = repo.root / "pkg/core.py"
    pre = target.read_bytes()

    res = preview_insert_adjacent(
        repo,
        path="pkg/core.py",
        name_path="helper",
        position="after",
        code="def double(x):\n    return x * 2\n",
    )

    assert res.ok is True
    defs = live_definitions(res.new_source)
    assert "double" in defs and "Calc/double" in defs
    assert target.read_bytes() == pre


# --- delete (m3-tests §2 rows 3–4) ------------------------------------------


def test_delete_no_callers_preview_splices_out(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    assert uses(repo, "sub") == []  # corpus ground truth: sub is isolated

    res = preview_delete(repo, path="arith.py", name_path="sub")

    assert isinstance(res, SpliceResult)
    assert res.ok is True
    assert res.error_code is None
    assert res.validation.ok is True
    assert res.bytes_changed > 0
    defs = live_definitions(res.new_source)
    assert "sub" not in defs  # removed
    assert "add" in defs  # neighbor intact
    add_s, add_e, bs, be = defs["add"][0]
    assert res.new_source[bs:be] == b"return a + b"
    assert _def_bytes(ARITH_BYTES, "add") in res.new_source
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 0


def test_delete_no_callers_apply_journal_reindex_undo(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    p = preview_delete(repo, path="arith.py", name_path="sub")
    assert p.ok is True

    res = apply_delete(repo, path="arith.py", name_path="sub")

    assert res.applied is True
    assert target.read_bytes() == p.new_source
    assert res.new_revision == _sha(p.new_source)
    assert journal_entries(state_dir) == 1
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(p.new_source)
    assert not any(s["name_path"] == "sub" for s in outline(repo, "arith.py"))
    # resolution preservation: add's cross-file caller survived the reindex
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }
    assert status(repo)["stale"] == []

    j = open_journal(journal_dir(repo, state_dir))
    undo = undo_last(j, repo, "arith.py")

    assert undo.ok is True
    assert undo.revision == _sha(pre)
    assert target.read_bytes() == pre  # undo restores the deleted def
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(pre)
    assert journal_entries(state_dir) == 0
    assert status(repo)["stale"] == []


def test_delete_with_callers_refusal_and_caller_list(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    expected_callers = {("caller.py", "use_add")}  # probed via read.uses

    p = preview_delete(repo, path="arith.py", name_path="add")
    a = apply_delete(repo, path="arith.py", name_path="add")

    assert p.ok is False
    assert p.error_code == "has_callers"
    assert p.callers  # caller list attached (actionable)
    for c in p.callers:
        assert "file" in c and "in_symbol" in c
    assert {(c["file"], c["in_symbol"]) for c in p.callers} == expected_callers
    # apply refusal carries the preview's error + caller list unchanged
    assert a.applied is False
    assert a.error_code == "has_callers"
    assert {(c["file"], c["in_symbol"]) for c in a.callers} == expected_callers
    assert target.read_bytes() == pre  # no mutation
    assert journal_entries(state_dir) == 0


def test_delete_unknown_target(repo):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = preview_delete(repo, path="arith.py", name_path="ghost")

    assert res.ok is False
    assert res.error_code == "unknown_target"
    assert target.read_bytes() == pre


def test_delete_ambiguous_target_candidates(repo):
    target = repo.root / "dupe.py"
    pre = target.read_bytes()

    res = preview_delete(repo, path="dupe.py", name_path="twin")

    assert res.ok is False
    assert res.error_code == "ambiguous_target"  # I2: never silently pick
    assert len(res.candidates) >= 2
    for c in res.candidates:
        assert c["path"] == "dupe.py"
        assert c["name_path"] == "twin"
        rng = c["range"]
        assert len(rng) == 2 and rng[0] < rng[1]
    assert target.read_bytes() == pre


# --- text_edit (m3-tests §2 rows 5–6) ----------------------------------------


def test_text_edit_unique_preview_exact_bytes(repo):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    assert ARITH_BYTES.count(b"return a + b") == 1  # corpus ground truth
    expected = ARITH_BYTES.replace(b"return a + b", b"return a + b + 0")

    res = preview_text_edit(
        repo, path="arith.py", find="return a + b", replace="return a + b + 0"
    )

    assert isinstance(res, SpliceResult)
    assert res.ok is True
    assert res.error_code is None
    assert res.validation.ok is True
    assert res.new_source == expected  # exact literal byte replacement
    assert res.bytes_changed > 0
    assert target.read_bytes() == pre


def test_text_edit_unique_apply_journal_reindex(repo, state_dir):
    target = repo.root / "arith.py"
    expected = ARITH_BYTES.replace(b"return a + b", b"return a + b + 0")

    res = apply_text_edit(
        repo, path="arith.py", find="return a + b", replace="return a + b + 0"
    )

    assert res.applied is True
    assert target.read_bytes() == expected
    assert res.new_revision == _sha(expected)
    assert journal_entries(state_dir) == 1
    # +4 bytes shift every later range: a stale graph is detectable
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(expected)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }
    assert status(repo)["stale"] == []


def test_text_edit_absent_unknown_target(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    p = preview_text_edit(repo, path="arith.py", find="def ghost(", replace="x")
    a = apply_text_edit(repo, path="arith.py", find="def ghost(", replace="x")

    assert p.ok is False
    assert p.error_code == "unknown_target"
    assert a.applied is False
    assert a.error_code == "unknown_target"
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 0


def test_text_edit_duplicate_ambiguous_match_offsets(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    expected_offsets = _occurrences(ARITH_BYTES, b"return a")
    assert len(expected_offsets) > 1  # corpus ground truth: [19, 52]

    p = preview_text_edit(repo, path="arith.py", find="return a", replace="return b")
    a = apply_text_edit(repo, path="arith.py", find="return a", replace="return b")

    assert p.ok is False
    assert p.error_code == "ambiguous_match"
    assert p.occurrences == expected_offsets  # occurrence offsets attached
    # apply refusal carries the preview's error + offsets unchanged
    assert a.applied is False
    assert a.error_code == "ambiguous_match"
    assert a.occurrences == expected_offsets
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 0


def test_text_edit_syntax_rejected(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    p = preview_text_edit(repo, path="arith.py", find="return a + b", replace="return +")
    a = apply_text_edit(repo, path="arith.py", find="return a + b", replace="return +")

    assert p.ok is False
    assert p.error_code == "syntax_rejected"  # I5 gate applies to text_edit
    assert p.validation.ok is False
    assert p.validation.errors
    for err in p.validation.errors:
        assert 0 <= err.start_byte <= err.end_byte
    assert a.applied is False
    assert a.error_code == "syntax_rejected"
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 0
