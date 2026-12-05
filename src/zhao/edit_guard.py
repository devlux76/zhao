"""Edit guards for agent swarms (v1 usage audit, Dec 2026).

Small, pure helpers the write path calls so that the most common LLM edit
mistakes are either handled the way the model meant or refused loudly, never
written silently:

* ``symbol_revision`` — a per-SYMBOL pin. ``revision`` on structural edits
  accepts it as well as the whole-file sha, so ten agents editing ten
  functions of one file no longer refuse each other.
* ``compile_errors`` — tree-sitter is error-tolerant: an empty or comment-only
  body, a mis-indented block or a class left empty by ``delete`` parse
  "cleanly". For Python the CPython compiler is the ground truth; a write that
  turns a compiling file into a non-compiling one is ``syntax_rejected``.
* ``prepare_replace`` — ``replace_body`` given a FULL definition
  (``def f(...):`` / decorators / ``class C:``) replaces the whole definition
  (signature changes) instead of nesting a duplicate ``def`` inside the old
  body. In body mode an existing docstring is kept unless the new code brings
  its own, and trailing blank lines in the snippet no longer accumulate.
"""

from __future__ import annotations

import ast
import hashlib
import re
import textwrap

_PY_SUFFIXES = (".py", ".pyi")
_EXPORT_HEAD = re.compile(r"^export\b(?:\s+default)?\s+")
_BRACE_KINDS = frozenset({"function", "method"})
_DEF_HEAD = re.compile(r"(?:async\s+def|def|class)\s+([A-Za-z_]\w*)")
_STRING_START = re.compile(r"""[rRbBuUfF]{0,2}(\"\"\"|'''|"|')""")


def is_python(path: str) -> bool:
    return path.endswith(_PY_SUFFIXES)


def symbol_revision(source: bytes, sym: dict) -> str:
    """Short sha of the symbol's exact bytes (decorators included)."""
    return hashlib.sha256(source[sym["start_byte"] : sym["end_byte"]]).hexdigest()[:16]


def compile_errors(path: str, source: bytes) -> list[tuple[int, int]]:
    """CPython compile errors as byte ranges (Python files only, else [])."""
    if not is_python(path):
        return []
    try:
        compile(source, path, "exec", flags=ast.PyCF_ONLY_AST, dont_inherit=True)
    except SyntaxError as exc:  # includes IndentationError / TabError
        lines = source.split(b"\n")
        lineno = max(1, min(exc.lineno or 1, len(lines)))
        start = sum(len(line) + 1 for line in lines[: lineno - 1])
        text = lines[lineno - 1].decode("utf-8", "replace")
        col = max(0, (exc.offset or 1) - 1)
        start += len(text[:col].encode("utf-8"))
        start = min(start, len(source))
        return [(start, min(start + 1, len(source)))]
    except ValueError:  # e.g. NUL bytes
        return [(0, min(1, len(source)))]
    return []


def compile_reason(source: bytes, path: str = "x.py") -> str | None:
    """CPython's message for the first compile error (e.g. "expected an
    indented block after function definition on line 3"), or None."""
    try:
        compile(source, path, "exec", flags=ast.PyCF_ONLY_AST, dont_inherit=True)
    except SyntaxError as exc:
        return exc.msg
    except ValueError as exc:
        return str(exc)
    return None


def new_compile_errors(path: str, pre: bytes | None, new: bytes) -> list[tuple[int, int]]:
    """Compile errors the edit INTRODUCES: a file that did not compile before
    (fixture, work in progress) is not held hostage by its existing errors."""
    if pre is not None and compile_errors(path, pre):
        return []
    return compile_errors(path, new)


def full_definition_name(path: str, code: str) -> str | None:
    """The defined name when ``code`` is ONE whole Python def/class (optionally
    decorated), else None. A body that merely starts with a nested def
    (``def helper(): ...`` then ``return helper()``) is a body, not a
    definition: it has more than one top-level statement."""
    if not is_python(path):
        return None
    text = textwrap.dedent(code.replace("\r\n", "\n").replace("\r", "\n"))
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None:
        if len(tree.body) == 1 and isinstance(
            tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return tree.body[0].name
        return None
    # Unparseable: decide from the first line so a broken full definition still
    # refuses (name_mismatch / syntax_rejected) instead of nesting inside the body.
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("@") or stripped.startswith("#"):
            continue
        if line[: len(line) - len(line.lstrip())]:
            return None  # first statement is indented: a body, not a def
        m = _DEF_HEAD.match(stripped)
        return m.group(1) if m else None
    return None


def _line_indent(source: bytes, byte: int) -> str:
    """Whitespace from the line start up to ``byte``, or "" if not pure ws."""
    start = source.rfind(b"\n", 0, byte) + 1
    prefix = source[start:byte]
    if not prefix:
        return ""
    if prefix.strip(b" \t"):
        return ""
    return prefix.decode("utf-8")


def _body_is_braced(source: bytes, sym: dict) -> bool:
    """True when the body slot is a block ``{...}``, not an expression body.

    The preceding-byte test separates a block-bodied arrow (``=> {``) from an
    object-literal expression body (``=> ({ ... })``, whose body node starts
    at the ``{`` inside the parentheses).
    """
    bs, be = sym["body_start"], sym["body_end"]
    if not source[bs:be].lstrip().startswith(b"{"):
        return False
    return not source[:bs].rstrip(b" \t\r\n").endswith(b"(")


def _brace_unit(source: bytes, sym: dict, base: str) -> str:
    """The original body's relative one-step indent (fallback two spaces)."""
    bs, be = sym["body_start"], sym["body_end"]
    raw = source[bs:be].decode("utf-8", "replace")
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) < 2:
        return "  "
    second = lines[1]
    indent = second[: len(second) - len(second.lstrip(" \t"))]
    if not indent.startswith(base):
        return "  "
    return indent[len(base):] or "  "


def braced_replace(
    path: str, source: bytes, sym: dict, code: str, pack
) -> tuple[int, int, str, str] | str | None:
    """TS brace-aware ``replace_body`` prep; None keeps the legacy splice."""
    if pack is None or getattr(pack, "full_definition_name", None) is None:
        return None
    kind = sym.get("kind")
    bs, be = sym["body_start"], sym["body_end"]
    if kind not in _BRACE_KINDS:
        return None
    leaf = sym["name_path"].rsplit("/", 1)[-1]
    raw = code.replace("\r\n", "\n").replace("\r", "\n")

    # Exact round trips stay the identity (checked before anything else).
    if code.encode("utf-8") == source[sym["start_byte"] : sym["end_byte"]]:
        return sym["start_byte"], sym["end_byte"], code, "definition"
    if code.encode("utf-8") == source[bs:be]:
        return bs, be, code, "body"

    # (a) whole definition / whole statement.
    name = pack.full_definition_name(path, code)
    if name is not None:
        if name != leaf:
            return "name_mismatch"
        start, end = sym["start_byte"], sym["end_byte"]
        orig = source[start:end].decode("utf-8", "replace")
        head = _EXPORT_HEAD.match(orig)
        if head and not _EXPORT_HEAD.match(raw.lstrip("\n")):
            start += head.end()  # keep the original `export [default] `
        return start, end, raw.strip("\n"), "definition"

    # (b) braces / (c) bare statement list - only for braced bodies.
    if _body_is_braced(source, sym):
        base = _line_indent(source, sym["start_byte"])
        unit = _brace_unit(source, sym, base)
        lines = raw.strip("\n").split("\n")
        first = next((ln for ln in lines if ln.strip()), "")
        last = next((ln for ln in reversed(lines) if ln.strip()), "")
        if first.startswith("{") and len(lines) == 1:  # `{ return x }` one-liner
            return bs, be, raw.strip("\n"), "body"  # verbatim, as today
        inner = lines
        if first.startswith("{") and last.rstrip().endswith("}"):  # braces form
            i = lines.index(first)
            j = len(lines) - 1 - lines[::-1].index(last)
            inner = lines[i + 1 : j]
        while inner and not inner[0].strip():
            inner.pop(0)
        while inner and not inner[-1].strip():
            inner.pop()
        ded = textwrap.dedent("\n".join(inner)).split("\n")
        out = ["{"] + [(unit + ln if ln.strip() else "") for ln in ded] + ["}"]
        return bs, be, "\n".join(out), "body"

    # Expression body (arrow const): a whole statement was handled above;
    # otherwise the code IS the new expression - splice verbatim. Send
    # `({ id: x })`, not `{ id: x }`, for an object-literal expression body.
    return bs, be, raw.strip("\n"), "body"


def braced_splice_indent(
    path: str, source: bytes, sym: dict, start: int, mode: str
) -> str | None:
    """Derived continuation indent for a brace-aware body/definition splice."""
    from zhao.packs import pack_for_path

    if getattr(pack_for_path(path), "full_definition_name", None) is None:
        return None
    if sym.get("kind") not in _BRACE_KINDS:
        return None
    return _line_indent(source, sym["start_byte"])


def _first_line(code: str) -> str:
    for line in code.replace("\r\n", "\n").split("\n"):
        if line.strip():
            return line.strip()
    return ""


def docstring_span(source: bytes, sym: dict) -> tuple[int, int] | None:
    """Byte span of the body's leading docstring literal (Python), or None."""
    body = source[sym["body_start"] : sym["body_end"]].decode("utf-8", "replace")
    m = _STRING_START.match(body)
    if m is None:
        return None
    quote = m.group(1)
    close = body.find(quote, m.end())
    while close != -1 and body[close - 1] == "\\":
        close = body.find(quote, close + 1)
    if close == -1:
        return None
    literal = body[: close + len(quote)]
    try:
        if not isinstance(ast.literal_eval(literal), str):
            return None
    except (SyntaxError, ValueError):
        return None
    return sym["body_start"], sym["body_start"] + len(literal.encode("utf-8"))


def prepare_replace(
    path: str, source: bytes, sym: dict, code: str
) -> tuple[int, int, str, str] | str:
    """Decide what ``replace_body`` splices: (start, end, code, mode) or an error code.

    mode "definition": ``code`` is the whole def/class of the same name — the
    entire definition range is replaced (signature changes). A different name
    refuses ``name_mismatch`` (renames go through ``rename``).
    mode "body": the body range; leading/trailing blank lines dropped, and an
    existing docstring kept when the new code does not start with one.
    """
    name = full_definition_name(path, code)
    leaf = sym["name_path"].rsplit("/", 1)[-1]
    if name is not None:
        if name != leaf:
            return "name_mismatch"
        return sym["start_byte"], sym["end_byte"], code.strip("\r\n"), "definition"
    from zhao.packs import pack_for_path

    pack = pack_for_path(path)
    if pack is not None and getattr(pack, "full_definition_name", None) is not None:
        out = braced_replace(path, source, sym, code, pack)
        if out is not None:
            return out
    start, end = sym["body_start"], sym["body_end"]
    if code.encode("utf-8") == source[start:end]:
        return start, end, code, "body"  # exact round trip stays the identity
    stripped = code.replace("\r\n", "\n").replace("\r", "\n")
    lines = stripped.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    stripped = "\n".join(lines)
    if is_python(path) and not _STRING_START.match(_first_line(stripped)):
        span = docstring_span(source, sym)
        if span is not None:
            doc = source[span[0] : span[1]].decode("utf-8").replace("\r\n", "\n")
            # Continuation lines carry the body column absolutely; make them
            # relative so the splice re-indents them exactly once.
            line_start = source.rfind(b"\n", 0, start) + 1
            col = source[line_start:start].decode("utf-8")
            if not col.strip():
                doc = "\n".join(
                    ln[len(col):] if ln.startswith(col) else ln for ln in doc.split("\n")
                )
            stripped = textwrap.dedent(stripped)
            stripped = doc + "\n" + stripped if stripped else doc
            # The docstring is the body's first line (column inherited); the
            # remaining lines are spliced at the body column like any body.
            return start, end, stripped, "body"
    return start, end, stripped, "body"


def tidy_blank_lines(source: bytes, at: int, eol: bytes, *, top_level: bool) -> bytes:
    """Collapse the blank-line run around byte ``at`` (a delete's junction) to
    PEP 8: at most two blank lines between top-level definitions, one inside a
    class, none at end of file (the file keeps one trailing newline)."""
    left, right = source[:at], source[at:]
    blanks = 0
    while left.endswith(eol + eol):
        left = left[: -len(eol)]
        blanks += 1
    while right.startswith(eol):
        right = right[len(eol):]
        blanks += 1
    if not right.strip():  # deleted the last definition: no blank tail
        return left if left.endswith(eol) or not left else left + eol
    keep = min(blanks, 2 if top_level else 1)
    return left + eol * keep + right
