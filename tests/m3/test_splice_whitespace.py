"""Regressions for bug 0104751: empty continuation lines in a replaced body
must keep ZERO trailing whitespace, and eval/dogfood/oracle.py's splice port
must stay byte-identical to the engine.

Contract (docs/specs/m3.md §3.5): blank lines inside an edited body carry no
re-indent whitespace; the frozen spike is untouched and the oracle is synced
so fidelity replay matches. Invariants: I1 (outside-body bytes unchanged) and
a clean parse still hold.

Hermetic: tmp_path repo + Ladybug store via the M2 ``build_indexed_repo``
factory (one handle per store); no network. The oracle is imported from the
repo (namespace package), never modified by these tests.

Flagged: the spec does not pin which line-ending style wins; the fixture is
LF-only so the dominant-ending rule is deterministic. The oracle-agreement
test also asserts the blank line is clean in the SHARED output: today engine
and oracle agree on the buggy bytes, so the agreement assertion alone would be
green — the cleanliness assertion is what makes the missing oracle sync (or an
unsynced engine fix) observable as RED.
"""

import pytest

from eval.dogfood import oracle as oracle_mod
from glyphon.read import outline
from glyphon.write import apply_replace_body, preview_replace_body
from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)

DOC_SOURCE = (
    b"def doc():\n"
    b"    return 1\n"
    b"\n"
    b"def tail():\n"
    b"    return 2\n"
)

# textwrap.dedent leaves line 2 EMPTY; the engine currently re-indents it to
# the body's 4-space column, producing a blank line of trailing whitespace.
NEW_BODY = '"""Summary.\n\nDetail line.\n"""\nreturn 3'


@pytest.fixture
def doc_repo(build_indexed_repo):
    """One indexed repo with the blank-line docstring target (one handle)."""
    return build_indexed_repo({"doc.py": DOC_SOURCE})


def _body_range(repo, name_path="doc"):
    syms = [s for s in outline(repo, "doc.py") if s["name_path"] == name_path]
    assert len(syms) == 1
    return syms[0]["body_start"], syms[0]["body_end"]


def _blank_line_after_summary(source: bytes) -> bytes:
    lines = source.split(b"\n")
    idx = next(i for i, line in enumerate(lines) if b"Summary." in line)
    return lines[idx + 1]


def test_blank_body_lines_have_zero_trailing_whitespace(doc_repo):
    preview = preview_replace_body(doc_repo, "doc.py", "doc", NEW_BODY)

    assert preview.ok is True
    assert _blank_line_after_summary(preview.new_source) == b""


def test_applied_blank_body_lines_have_zero_trailing_whitespace(doc_repo):
    res = apply_replace_body(doc_repo, "doc.py", "doc", NEW_BODY)

    assert res.applied is True
    on_disk = (doc_repo.root / "doc.py").read_bytes()
    assert _blank_line_after_summary(on_disk) == b""


def test_blank_line_fix_preserves_outside_body_bytes_i1(doc_repo):
    source = (doc_repo.root / "doc.py").read_bytes()
    start, end = _body_range(doc_repo)
    preview = preview_replace_body(doc_repo, "doc.py", "doc", NEW_BODY)
    assert preview.ok is True
    out = preview.new_source

    suffix_len = len(source) - end
    assert out[:start] == source[:start]
    assert out[len(out) - suffix_len:] == source[end:]


def test_oracle_splice_byte_identical_to_engine_and_clean(doc_repo):
    source = (doc_repo.root / "doc.py").read_bytes()
    start, end = _body_range(doc_repo)
    preview = preview_replace_body(doc_repo, "doc.py", "doc", NEW_BODY)
    assert preview.ok is True

    oracle_out = oracle_mod.splice(source, start, end, NEW_BODY)

    assert preview.new_source == oracle_out  # port agreement (sync pin)
    assert _blank_line_after_summary(oracle_out) == b""  # shared output is clean
