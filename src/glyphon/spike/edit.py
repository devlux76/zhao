"""M0 spike edit: replace_body as a byte splice with re-indentation.

Contract: docs/specs/m0.md §4, invariant I1 (every byte outside sym.body
is unchanged). Line endings of new_body are normalized to the source's
dominant ending; bytes outside the splice keep their endings. An empty
new_body is a valid splice — whether the result parses is validate()'s
concern, so this never raises on it.
"""

import textwrap

from glyphon.spike.parser import Symbol


def replace_body(
    source: bytes, sym: Symbol, new_body: str, indent: str = "    "
) -> bytes:
    """Splice new_body into sym.body, re-indented to the body's column."""
    start, end = sym.body.start_byte, sym.body.end_byte

    # Dominant line ending of the source: CRLF if CRLF dominates, else LF.
    crlf = source.count(b"\r\n")
    lf_only = source.count(b"\n") - crlf
    ending = "\r\n" if crlf > lf_only else "\n"

    # Normalize new_body endings, strip any common base indent (relative
    # indentation is preserved), then re-indent to the body's column.
    normalized = new_body.replace("\r\n", "\n").replace("\r", "\n")
    lines = textwrap.dedent(normalized).split("\n")

    # The body block starts at its first statement, after the line's
    # indentation; that indentation is outside sym.body and preserved by
    # I1, so the first line inherits the column for free. Continuation
    # lines get the same whitespace prefix.
    line_start = source.rfind(b"\n", 0, start) + 1
    prefix_ws = source[line_start:start]
    if prefix_ws.strip():
        # Body starts mid-line after non-whitespace (e.g. `def f(): pass`);
        # fall back to the indent unit for continuation lines.
        prefix_ws = indent.encode("utf-8")
    continuation = [prefix_ws + line.encode("utf-8") for line in lines[1:]]
    spliced = lines[0].encode("utf-8")
    if continuation:
        spliced += ending.encode("utf-8") + ending.encode("utf-8").join(continuation)

    return source[:start] + spliced + source[end:]
