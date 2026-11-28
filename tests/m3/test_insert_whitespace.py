"""Regressions for bug 2b74ace: insert_adjacent must not re-indent blank
lines — the same whitespace class bug 0104751 fixed for _splice
(tests/m3/test_splice_whitespace.py); eval/dogfood/oracle.py's
insert_adjacent port must stay byte-identical to the engine.

Contract (m3.md §3.2, bug 0104751 convention extended to the insert path):
every inserted line takes the target's own-line indentation prefix, EXCEPT
blank lines, which keep ZERO trailing whitespace. Blank means EMPTY after
the engine's textwrap.dedent (dedent normalizes whitespace-only lines to
empty, so "    \\n" between defs is covered too).

Hermetic: tmp_path repo + Ladybug store via the M2 ``build_indexed_repo``
factory (one handle per store); no network. The oracle is imported from the
repo (namespace package), never modified by these tests.

Flagged: the spec does not pin which line-ending style wins; the fixture is
LF-only so the dominant-ending rule is deterministic. The blank lines are
only observable when the target carries an indent (module-level targets
have an empty prefix), so the fixture nests the target inside a class.
The oracle-agreement test also asserts the blank lines are clean in the
SHARED output: today engine and oracle agree on the buggy bytes, so the
agreement assertion alone would be green — the cleanliness assertion is
what makes the missing oracle sync (or an unsynced engine fix) observable
as RED.
"""

import pytest

from eval.dogfood import oracle as oracle_mod
from zhao.read import outline
from zhao.write import apply_insert_adjacent, preview_insert_adjacent
from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)

CLASS_SOURCE = (
    b"class C:\n"
    b"    def m(x):\n"
    b"        return x\n"
    b"\n"
    b"    def n(y):\n"
    b"        return y\n"
)

# textwrap.dedent leaves BOTH gap lines EMPTY (after the docstring summary
# and between the two defs); insert_adjacent currently re-indents them to
# the target's 4-space column, leaving blank lines of trailing whitespace.
INSERT_CODE = (
    'def helper(x):\n'
    '    """Summary.\n'
    '\n'
    '    Detail line.\n'
    '    """\n'
    '    return x\n'
    '\n'
    'def helper2(y):\n'
    '    return y\n'
)


@pytest.fixture
def class_repo(build_indexed_repo):
    """One indexed repo with the nested (4-space-indented) insert target."""
    return build_indexed_repo({"cls.py": CLASS_SOURCE})


def _blank_lines_between(source: bytes, anchor_after: bytes, anchor_before: bytes) -> list[bytes]:
    """The blank (non-code) lines strictly between the first line containing
    anchor_after and the next line containing anchor_before."""
    lines = source.split(b"\n")
    ia = next(i for i, line in enumerate(lines) if anchor_after in line)
    ib = next(i for i in range(ia + 1, len(lines)) if anchor_before in lines[i])
    return [line for line in lines[ia + 1 : ib] if not line.strip()]


def test_blank_inserted_lines_have_zero_trailing_whitespace(class_repo):
    preview = preview_insert_adjacent(
        class_repo, "cls.py", "C/m", "after", INSERT_CODE
    )

    assert preview.ok is True
    # blank line inside the inserted docstring (after "Summary.")
    assert _blank_lines_between(preview.new_source, b"Summary.", b"Detail line.") == [b""]
    # the window between the two inserted defs holds exactly its two blank
    # lines (docstring gap + def-def gap), each fully empty
    assert _blank_lines_between(preview.new_source, b"def helper(x):", b"def helper2(y):") == [b"", b""]


@pytest.mark.parametrize("position", ["before", "after"])
def test_insert_never_emits_whitespace_only_lines(class_repo, position):
    preview = preview_insert_adjacent(
        class_repo, "cls.py", "C/m", position, INSERT_CODE
    )

    assert preview.ok is True
    for line in preview.new_source.split(b"\n"):
        assert line.strip() or line == b""  # no "    " blank lines


def test_applied_blank_inserted_lines_have_zero_trailing_whitespace(class_repo):
    res = apply_insert_adjacent(class_repo, "cls.py", "C/m", "after", INSERT_CODE)

    assert res.applied is True
    on_disk = (class_repo.root / "cls.py").read_bytes()
    assert _blank_lines_between(on_disk, b"Summary.", b"Detail line.") == [b""]
    assert _blank_lines_between(on_disk, b"def helper(x):", b"def helper2(y):") == [b"", b""]


def test_blank_line_fix_preserves_outside_insert_bytes_i1(class_repo):
    source = (class_repo.root / "cls.py").read_bytes()
    syms = [s for s in outline(class_repo, "cls.py") if s["name_path"] == "C/m"]
    assert len(syms) == 1
    # after-insert ground truth (write_ops._insert_adjacent_on): the point is
    # just past the newline closing the target's def; bytes outside [point,
    # point] must survive verbatim (I1: an insertion only ADDS bytes).
    nl = source.find(b"\n", syms[0]["end_byte"])
    point = nl + 1 if nl != -1 else len(source)
    preview = preview_insert_adjacent(class_repo, "cls.py", "C/m", "after", INSERT_CODE)
    assert preview.ok is True
    out = preview.new_source

    assert out[:point] == source[:point]
    assert out[len(out) - (len(source) - point) :] == source[point:]


def test_oracle_insert_byte_identical_to_engine_and_clean(class_repo):
    source = (class_repo.root / "cls.py").read_bytes()
    preview = preview_insert_adjacent(class_repo, "cls.py", "C/m", "after", INSERT_CODE)
    assert preview.ok is True

    oracle_out = oracle_mod.insert_adjacent(source, "C/m", "after", INSERT_CODE)

    assert preview.new_source == oracle_out  # port agreement (sync pin)
    assert _blank_lines_between(oracle_out, b"Summary.", b"Detail line.") == [b""]
    assert _blank_lines_between(oracle_out, b"def helper(x):", b"def helper2(y):") == [b"", b""]
