"""edit contract tests — docs/specs/m0-tests.md §3 (m0.md §4, invariant I1).

Covers: basic replace, byte-preservation property (Hypothesis), re-indent,
CRLF line endings, empty body.
"""

from hypothesis import given, settings
from hypothesis import strategies as st

from glyphon.spike.edit import replace_body
from glyphon.spike.parser import find_function, parse
from glyphon.spike.validate import validate

# --- Hypothesis strategy: small valid functions + valid replacement bodies ---

_SAFE_NAMES = ["f", "fn", "compute", "helper", "work", "task", "calc", "run"]
_STATEMENTS = ["return x", "return x + 1", "y = x * 2", "pass", "return 0"]


@st.composite
def function_and_replacement(draw):
    """A valid single-function source and a valid single/multi-line new body."""
    name = draw(st.sampled_from(_SAFE_NAMES))
    stmt = st.sampled_from(_STATEMENTS)
    new_body = draw(
        st.one_of(
            stmt,
            st.tuples(stmt, stmt).map(lambda p: p[0] + "\n" + p[1]),
            st.tuples(stmt, stmt).map(lambda p: "if x:\n    " + p[0] + "\n" + p[1]),
        )
    )
    indented = "\n".join("    " + line for line in new_body.split("\n"))
    source = ("def " + name + "(x):\n" + indented + "\n").encode()
    return source, name, new_body


def test_basic_replace(sample_source):
    sym = find_function(parse(sample_source), "add")
    out = replace_body(sample_source, sym, "return a - b")

    assert validate(out).ok is True
    new_sym = find_function(parse(out), "add")
    assert out[new_sym.body.start_byte : new_sym.body.end_byte].strip() == b"return a - b"
    # signature (everything before the body) unchanged
    assert out[: sym.body.start_byte] == sample_source[: sym.body.start_byte]


@given(function_and_replacement())
@settings(max_examples=50, derandomize=True, database=None, deadline=None)
def test_byte_preservation_property(case):
    """I1: every byte outside sym.body is unchanged."""
    source, name, new_body = case
    sym = find_function(parse(source), name)
    out = replace_body(source, sym, new_body)

    assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
    assert out[sym.body.end_byte :] == source[sym.body.end_byte :]


def test_reindent(sample_source):
    sym = find_function(parse(sample_source), "add")
    new_body = "if a:\n    return a\nreturn b"
    out = replace_body(sample_source, sym, new_body)

    assert validate(out).ok is True
    lines = out.splitlines()
    i = lines.index(b"    if a:")
    # first line inherits the body column (4); relative indent preserved
    assert lines[i : i + 3] == [b"    if a:", b"        return a", b"    return b"]


def test_line_endings_crlf(sample_source):
    source = sample_source.replace(b"\n", b"\r\n")
    sym = find_function(parse(source), "add")
    out = replace_body(source, sym, "x = a\r\nreturn x")

    # CRLF preserved outside the splice ...
    assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
    assert out[sym.body.end_byte :] == source[sym.body.end_byte :]
    # ... and within it: no bare LF anywhere
    assert b"\n" not in out.replace(b"\r\n", b"")
    assert validate(out).ok is True


def test_empty_body(sample_source):
    sym = find_function(parse(sample_source), "add")
    out = replace_body(sample_source, sym, "")

    assert isinstance(out, bytes)
    assert out[: sym.body.start_byte] == sample_source[: sym.body.start_byte]
    assert out[sym.body.end_byte :] == sample_source[sym.body.end_byte :]
