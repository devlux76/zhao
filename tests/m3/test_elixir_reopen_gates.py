"""Reopened defmodule: the remaining ambiguous-target gates (bug c749e95).

docs/specs/elixir-pack.md §2 decided: duplicate module records are KEPT
(one per defmodule block, the Python/TS/Go duplicate-definition
convention) and the ambiguity is refused DOWNSTREAM on every structural
op. test_elixir_reopen.py pins rename + replace_body; this file pins the
rest of the §2 claim — delete, insert_adjacent and the batch path refuse
with ALL block candidates — plus the cross-FILE reopen case (Elixir
allows the same module in two files): reads show both records, refs to
the duplicated module name stay unresolved (zero-FP), and a structural
op addresses the named file only (per-file gate).
"""

from zhao.graph import _rows
from zhao.read import uses, where
from zhao.write import (
    preview_batch,
    preview_delete,
    preview_insert_adjacent,
)
from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)
from m3.test_elixir_reopen import (
    FUNCTION_RANGES,
    R1,
    R2,
    REOPEN_EX,
    SOLO_EX,
)

BAR_CODE = "defmodule Bar do\nend\n"
SOLO_CODE = "defmodule Solo do\n  def ident(y), do: y\nend\n"

# Cross-file reopen (spec §1: 1:N file→module; Elixir reopens accumulate).
A_EX = b"defmodule Foo do\n  def shared(x), do: x\nend\n\n# tail\n"
B_EX = b"defmodule Foo do\n  def other(y), do: y\nend\n"
CALLER_EX = b"defmodule Caller do\n  def go(z), do: Foo.shared(z)\nend\n"

X_PY = b"def twin():\n    return 1\n"
Y_PY = b"def twin():\n    return 2\n"


# --- same-file reopen: every structural op refuses --------------------------


def test_reopen_delete_module_refuses_ambiguous(build_indexed_repo):
    """§2: delete on the duplicated module name_path refuses with BOTH
    block candidates (the gate the spec claims; unpinned before this)."""
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-del")
    target = repo.root / "foo.ex"
    pre = target.read_bytes()

    res = preview_delete(repo, path="foo.ex", name_path="Foo")

    assert res.ok is False
    assert res.error_code == "ambiguous_target"  # I2: never silently pick
    assert {tuple(c["range"]) for c in res.candidates} == {R1, R2}
    for c in res.candidates:
        assert c["path"] == "foo.ex" and c["name_path"] == "Foo"
    assert target.read_bytes() == pre  # zero mutation


def test_reopen_delete_function_refuses_ambiguous(build_indexed_repo):
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-delfn")
    target = repo.root / "foo.ex"
    pre = target.read_bytes()

    res = preview_delete(repo, path="foo.ex", name_path="Foo/a/1")

    assert res.ok is False
    assert res.error_code == "ambiguous_target"
    assert {tuple(c["range"]) for c in res.candidates} == {
        tuple(bounds) for bounds in FUNCTION_RANGES
    }
    assert target.read_bytes() == pre


def test_reopen_insert_adjacent_module_refuses_ambiguous(build_indexed_repo):
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-ins")
    target = repo.root / "foo.ex"
    pre = target.read_bytes()

    res = preview_insert_adjacent(repo, "foo.ex", "Foo", "after", BAR_CODE)

    assert res.ok is False
    assert res.error_code == "ambiguous_target"
    assert {tuple(c["range"]) for c in res.candidates} == {R1, R2}
    assert target.read_bytes() == pre


def test_reopen_batch_refuses_ambiguous_zero_mutation(build_indexed_repo):
    """The batch path re-resolves every op against the evolving source;
    the ambiguous delete op must refuse the WHOLE batch (write_ops.py
    preview_batch: ANY op refusal ⇒ batch refusal, pre-batch bytes)."""
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-batch")
    target = repo.root / "foo.ex"
    pre = target.read_bytes()

    res = preview_batch(repo, "foo.ex", [
        {"op": "replace_body", "name_path": "Foo/b/1", "code": "w", "indent": "  "},
        {"op": "delete", "name_path": "Foo"},
    ])

    assert res.ok is False
    assert res.error_code == "ambiguous_target"
    assert {tuple(c["range"]) for c in res.candidates} == {R1, R2}
    assert res.new_source == pre  # batch never landed
    assert target.read_bytes() == pre


def test_insert_adjacent_refuses_colliding_module_name(build_indexed_repo):
    """The engine refuses to CREATE a new same-name_path module record:
    inserting `defmodule Solo` next to the existing Solo hits the
    collision gate (write_ops._insert_adjacent_on)."""
    repo = build_indexed_repo({"solo.ex": SOLO_EX}, name="reopen-collide")
    target = repo.root / "solo.ex"
    pre = target.read_bytes()

    res = preview_insert_adjacent(repo, "solo.ex", "Solo", "after", SOLO_CODE)

    assert res.ok is False
    assert res.error_code == "collision"
    assert target.read_bytes() == pre


# --- cross-file reopen -------------------------------------------------------


def test_cross_file_reopen_where_reports_both_records(build_indexed_repo):
    """`where` keeps the raw duplicate: both module records, in both files."""
    repo = build_indexed_repo(
        {"a.ex": A_EX, "b.ex": B_EX}, name="reopen-xfile-where"
    )

    hits = [w for w in where(repo, "Foo") if w["name_path"] == "Foo"]

    assert {(h["file"], h["kind"]) for h in hits} == {
        ("a.ex", "module"),
        ("b.ex", "module"),
    }


def test_cross_file_reopen_refuses_resolution(build_indexed_repo):
    """Zero-FP: `Foo` has two present definitions and no conventional
    foo.ex, so the qualified call never binds — the ref stays unresolved
    and collects no USES (Go ambiguous_refusal precedent, conformance §10)."""
    repo = build_indexed_repo(
        {"a.ex": A_EX, "b.ex": B_EX, "caller.ex": CALLER_EX},
        name="reopen-xfile-ref",
    )

    assert not any(h["file"] == "caller.ex" for h in uses(repo, "Foo/shared/1"))
    unresolved = {
        (r[0], r[1])
        for r in _rows(
            repo.graph,
            "MATCH (r:Ref) WHERE r.resolved = false AND r.target_name = $t "
            "RETURN r.file, r.start_byte",
            {"t": "Foo__shared/1"},
        )
    }
    assert unresolved == {("caller.ex", CALLER_EX.index(b"Foo.shared(z)"))}


def test_cross_file_reopen_write_targets_named_file_only(build_indexed_repo):
    """Structural ops are addressed by (path, name_path) — a duplicate in
    ANOTHER file is a different record and is never rewritten (per-file
    gate, write.py:289). Parity with the Python cross-file twin below."""
    repo = build_indexed_repo({"a.ex": A_EX, "b.ex": B_EX}, name="reopen-xfile-w")
    pre_a, pre_b = (repo.root / "a.ex").read_bytes(), (repo.root / "b.ex").read_bytes()

    res = preview_delete(repo, path="a.ex", name_path="Foo")

    assert res.ok is True  # single match INSIDE a.ex
    assert b"defmodule Foo" not in res.new_source
    assert b"# tail" in res.new_source
    assert (repo.root / "a.ex").read_bytes() == pre_a  # preview never mutates
    assert (repo.root / "b.ex").read_bytes() == pre_b


def test_cross_file_duplicate_proceeds_python_too(build_indexed_repo):
    """Convention proof: the same per-file gate is what the Python pack
    already does for twins in two files (only SAME-file duplicates refuse)."""
    repo = build_indexed_repo({"x.py": X_PY, "y.py": Y_PY}, name="xfile-python")
    pre_y = (repo.root / "y.py").read_bytes()

    res = preview_delete(repo, path="x.py", name_path="twin")

    assert res.ok is True  # x.py alone: the other file's twin is a different record
    assert res.new_source == b""
    assert (repo.root / "y.py").read_bytes() == pre_y  # preview never mutates
