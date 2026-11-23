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
    """A valid single-function source and an INDEPENDENT new body.

    Original and replacement bodies are drawn separately so length-changing
    splices are exercised (I1 must hold regardless of length delta).
    """
    name = draw(st.sampled_from(_SAFE_NAMES))
    stmt = st.sampled_from(_STATEMENTS)
    body_st = st.one_of(
        stmt,
        st.tuples(stmt, stmt).map(lambda p: p[0] + "\n" + p[1]),
        st.tuples(stmt, stmt).map(lambda p: "if x:\n    " + p[0] + "\n" + p[1]),
    )
    orig_body = draw(body_st)
    new_body = draw(body_st)
    indented = "\n".join("    " + line for line in orig_body.split("\n"))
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
    """I1: every byte outside sym.body is unchanged (length-changing splices).

    The suffix is compared at the shifted offset: a splice changes file
    length, so absolute source offsets are invalid for the output suffix.
    """
    source, name, new_body = case
    sym = find_function(parse(source), name)
    out = replace_body(source, sym, new_body)

    assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
    suffix_len = len(source) - sym.body.end_byte
    assert out[len(out) - suffix_len :] == source[sym.body.end_byte :]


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

    # CRLF preserved outside the splice (suffix at the shifted offset) ...
    assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
    suffix_len = len(source) - sym.body.end_byte
    assert out[len(out) - suffix_len :] == source[sym.body.end_byte :]
    # ... and within it: no bare LF anywhere
    assert b"\n" not in out.replace(b"\r\n", b"")
    assert validate(out).ok is True


def test_empty_body(sample_source):
    sym = find_function(parse(sample_source), "add")
    out = replace_body(sample_source, sym, "")

    assert isinstance(out, bytes)
    assert out[: sym.body.start_byte] == sample_source[: sym.body.start_byte]
    suffix_len = len(sample_source) - sym.body.end_byte
    assert out[len(out) - suffix_len :] == sample_source[sym.body.end_byte :]
    # An empty body is a valid splice; parse-validity is validate's concern.


def test_decorated_function_replace():
    source = b"@cache\ndef cached(x):\n    return x\n"
    sym = find_function(parse(source), "cached")
    assert sym is not None
    out = replace_body(source, sym, "return x * 2")

    # decorator + signature byte-identical; body replaced; still parses
    assert out.startswith(b"@cache\ndef cached(x):\n")
    assert validate(out).ok is True
    new_sym = find_function(parse(out), "cached")
    assert out[new_sym.body.start_byte : new_sym.body.end_byte].strip() == b"return x * 2"


def test_mid_line_body():
    # body starts mid-line (`def f(): pass`): first replacement line is
    # spliced mid-line; continuation lines use the indent unit (I1 holds)
    source = b"def f(): pass\n"
    sym = find_function(parse(source), "f")
    out = replace_body(source, sym, "x = 1\nreturn x")

    assert out == b"def f(): x = 1\n    return x\n"
    assert validate(out).ok is True
    # I1: every byte before the mid-line body start is unchanged
    assert out[: sym.body.start_byte] == source[: sym.body.start_byte]
