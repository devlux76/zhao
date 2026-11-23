"""M3.2 transactions — apply_batch + revision gate + preview-is-a-promise
across ALL new tools (docs/specs/m3-tests.md §2 rows 7–11; m3.md §3.2).

Red-first: the op functions do not exist yet; collection fails with
ImportError until M3.2 lands. Shared helpers/constants: m3.write_ops_util;
single-op cases: test_write_ops.py (split for the repository's <=500-line
rule; test bodies unchanged from the tester's red suite).
"""

import os

import pytest

from glyphon.journal import open_journal, undo_last
from glyphon.read import status, uses
from glyphon.write import (
    SpliceResult,
    apply_batch,
    apply_delete,
    apply_insert_adjacent,
    apply_text_edit,
    file_revision,
    preview_batch,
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
    BATCH_OPS,
    MUL_CODE,
    _def_bytes,
    _oracle_ranges,
    _outline_ranges,
    _sha,
)


# --- apply_batch (m3-tests §2 rows 7–9) --------------------------------------


def test_batch_clean_preview_cumulative(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    # op2's find is ABSENT from the original source: a batch resolved
    # against the original (not the evolving intermediate) must refuse.
    assert ARITH_BYTES.count(b"return a * b") == 0

    res = preview_batch(repo, path="arith.py", ops=BATCH_OPS)

    assert isinstance(res, SpliceResult)
    assert res.ok is True
    assert res.error_code is None
    assert res.validation.ok is True
    defs = live_definitions(res.new_source)
    assert {"add", "sub", "mul"} <= set(defs)
    # net effect of op1+op2 on add's body; op3 inserted mul AFTER sub
    assert res.new_source[defs["add"][0][2] : defs["add"][0][3]] == b"return a * b * 1"
    assert res.new_source[defs["sub"][0][2] : defs["sub"][0][3]] == b"return a - b"
    assert defs["add"][0][0] < defs["sub"][0][0] < defs["mul"][0][0]
    # op2 shifted sub by +4 bytes; op3 still spliced at the SHIFTED range:
    # sub's definition survives verbatim (I1 across the whole batch)
    assert _def_bytes(ARITH_BYTES, "sub") in res.new_source
    assert _def_bytes(ARITH_BYTES, "add").split(b"\n")[0] in res.new_source
    assert target.read_bytes() == pre  # preview: zero mutation
    assert journal_entries(state_dir) == 0


def test_batch_apply_one_journal_one_write_one_reindex(repo, state_dir, tmp_path, monkeypatch):
    import glyphon.write as w

    target = repo.root / "arith.py"
    pre = target.read_bytes()
    # ONE reindex: spy the engine entry point (write.py's import style; also
    # cover the write_ops split layout if it exists).
    calls = []
    real = w.index_repo

    def spy(root, graph, *a, **k):
        calls.append(1)
        return real(root, graph, *a, **k)

    monkeypatch.setattr(w, "index_repo", spy)
    try:
        import glyphon.write_ops as wo
    except ImportError:
        pass
    else:
        if hasattr(wo, "index_repo"):
            monkeypatch.setattr(wo, "index_repo", spy)
    # ONE atomic write: the hard link keeps the ORIGINAL inode alive; an
    # in-place write (or a second write) would betray it (m2 convention).
    link = tmp_path / "pre_image.lnk"
    os.link(target, link)
    entries = sorted(p.name for p in repo.root.iterdir())
    p = preview_batch(repo, path="arith.py", ops=BATCH_OPS)
    assert p.ok is True

    res = apply_batch(repo, path="arith.py", ops=BATCH_OPS)

    assert res.applied is True
    assert isinstance(res.batch_id, str) and res.batch_id
    assert len(calls) == 1  # ONE reindex for the whole batch
    assert journal_entries(state_dir) == 1  # ONE journal entry (batch pre-image)
    assert target.read_bytes() == p.new_source
    assert link.read_bytes() == pre  # ONE tmp+rename write, never in place
    assert sorted(pn.name for pn in repo.root.iterdir()) == entries  # no tmp leftovers
    assert res.new_revision == _sha(p.new_source)
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(p.new_source)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == {
        ("caller.py", "use_add")
    }
    assert status(repo)["stale"] == []


def test_batch_undo_restores_whole_pre_batch(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    res = apply_batch(repo, path="arith.py", ops=BATCH_OPS)
    assert res.applied is True
    assert target.read_bytes() != pre
    assert journal_entries(state_dir) == 1

    j = open_journal(journal_dir(repo, state_dir))
    undo = undo_last(j, repo, "arith.py")

    assert undo.ok is True  # ONE entry => one undo restores the WHOLE batch
    assert undo.revision == _sha(pre)
    assert target.read_bytes() == pre
    assert file_revision(repo, "arith.py") == _sha(pre)
    assert _outline_ranges(repo, "arith.py") == _oracle_ranges(pre)
    assert journal_entries(state_dir) == 0
    assert status(repo)["stale"] == []


@pytest.mark.parametrize(
    "ops, expected_code",
    [
        # second op refuses: absent find
        (
            [
                BATCH_OPS[0],
                {"op": "text_edit", "find": "no_such_literal", "replace": "x"},
            ],
            "unknown_target",
        ),
        # first op refuses: collision; the later good op must NOT run
        (
            [
                {
                    "op": "insert_adjacent",
                    "name_path": "add",
                    "position": "after",
                    "code": "def sub(a, b):\n    return 0\n",
                },
                BATCH_OPS[0],
            ],
            "collision",
        ),
    ],
)
def test_batch_any_op_refusal_zero_mutation(repo, state_dir, ops, expected_code):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    p = preview_batch(repo, path="arith.py", ops=ops)
    a = apply_batch(repo, path="arith.py", ops=ops)

    assert p.ok is False
    assert p.error_code == expected_code  # the refusing op's error surfaces
    assert a.applied is False
    assert a.error_code == expected_code
    assert target.read_bytes() == pre  # ZERO mutation, all-or-nothing
    assert journal_entries(state_dir) == 0  # no journal entry


def test_batch_conflict_overlapping_ops(repo, state_dir):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    # two structural ops claim the SAME body range: incompatible overlap
    ops = [
        {"op": "replace_body", "name_path": "add", "code": "return a - b"},
        {"op": "replace_body", "name_path": "add", "code": "return a * b"},
    ]

    p = preview_batch(repo, path="arith.py", ops=ops)
    a = apply_batch(repo, path="arith.py", ops=ops)

    assert p.ok is False
    assert p.error_code == "batch_conflict"
    assert a.applied is False
    assert a.error_code == "batch_conflict"
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 0


# --- revision gate on ALL new tools (m3-tests §2 row 10) ---------------------

STALE = "0" * 64


def _tool_args(tool: str) -> dict:
    if tool == "insert_adjacent":
        return {"name_path": "add", "position": "after", "code": MUL_CODE}
    if tool == "delete":
        return {"name_path": "sub"}  # no callers: the stale gate is reachable
    if tool == "text_edit":
        return {"find": "return a + b", "replace": "return a + b + 0"}
    if tool == "batch":
        return {"ops": BATCH_OPS}
    raise AssertionError(tool)


def _preview(tool, repo, **kw):
    fn = {
        "insert_adjacent": preview_insert_adjacent,
        "delete": preview_delete,
        "text_edit": preview_text_edit,
        "batch": preview_batch,
    }[tool]
    return fn(repo, path="arith.py", **kw)


def _apply(tool, repo, **kw):
    fn = {
        "insert_adjacent": apply_insert_adjacent,
        "delete": apply_delete,
        "text_edit": apply_text_edit,
        "batch": apply_batch,
    }[tool]
    return fn(repo, path="arith.py", **kw)


@pytest.mark.parametrize("tool", ["insert_adjacent", "delete", "text_edit", "batch"])
def test_revision_gate_preview(repo, tool):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = _preview(tool, repo, revision=STALE, **_tool_args(tool))

    assert res.ok is False
    assert res.error_code == "stale_revision"
    assert isinstance(res.candidates, list)
    if tool != "text_edit":
        # structural tools attach re-resolved candidates (I3); text_edit has
        # no structural target, so its candidates list may be empty.
        assert res.candidates
        assert any(c["path"] == "arith.py" for c in res.candidates)
    assert target.read_bytes() == pre


@pytest.mark.parametrize("tool", ["insert_adjacent", "delete", "text_edit", "batch"])
def test_revision_gate_apply(repo, state_dir, tool):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    res = _apply(tool, repo, revision=STALE, **_tool_args(tool))

    assert res.applied is False
    assert res.error_code == "stale_revision"
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 0


# --- preview-is-a-promise for each new tool (m3-tests §2 row 11) -------------


@pytest.mark.parametrize("tool", ["insert_adjacent", "delete", "text_edit", "batch"])
def test_preview_is_a_promise(repo, tool):
    target = repo.root / "arith.py"
    args = _tool_args(tool)
    p = _preview(tool, repo, **args)
    assert p.ok is True

    r = _apply(tool, repo, **args)

    assert r.applied is True
    assert target.read_bytes() == p.new_source
    assert r.new_revision == _sha(p.new_source)
    assert r.diff == p.diff
    assert r.bytes_changed == p.bytes_changed
    assert r.validation == p.validation
