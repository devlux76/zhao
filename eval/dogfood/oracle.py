"""Independent tree-sitter oracle for the M2.3 dogfood scorer.

Ported in STYLE from eval/b0/runner.py (top_level_bodies / i1_holds /
replay), generalized to slash-delimited name_paths ("Class/method",
"outer/inner") and extended with the production splice semantics
(write.py:_splice is itself a port of the frozen spike). This module
imports NO zhao code: ground truth must not come from the engine
under test (m2-tests.md §6, M2.3 brief).

Only Python files are scored (all dogfood tasks target .py files).
"""

from __future__ import annotations

import os
import textwrap

import tree_sitter
import tree_sitter_python
from tree_sitter import Language, Parser

_PARSER = Parser(Language(tree_sitter_python.language()))

_DEF_TYPES = ("function_definition", "class_definition")


def parse(source: bytes):
    """Tolerant parse; error nodes are surfaced by validate_ok, never raised."""
    return _PARSER.parse(source)


def symbol_bodies(source: bytes) -> dict[str, list]:
    """name_path -> [body block nodes], mirroring the indexer's scope walk
    (packs/python.py extract): decorated definitions unwrap to their inner
    def; scopes join with '/'. Nodes stay valid while the tree is alive."""
    out: dict[str, list] = {}

    def visit(node, scopes: tuple) -> None:
        inner = None
        if node.type == "decorated_definition":
            cand = node.child_by_field_name("definition")
            if cand is not None and cand.type in _DEF_TYPES:
                inner = cand
        elif node.type in _DEF_TYPES:
            inner = node
        if inner is not None:
            name_node = inner.child_by_field_name("name")
            body = inner.child_by_field_name("body")
            if name_node is not None and body is not None:
                name = name_node.text.decode("utf-8", "replace")
                np = "/".join(scopes + (name,))
                out.setdefault(np, []).append(body)
                new_scopes = scopes + (name,)
                for ch in node.children:
                    if ch.id == inner.id:
                        for c2 in inner.children:
                            visit(c2, new_scopes)
                    else:
                        visit(ch, new_scopes)
                return
        for ch in node.children:
            visit(ch, scopes)

    visit(parse(source).root_node, ())
    return out


def unique_body(source: bytes, name_path: str):
    """The single body block node for name_path. KeyError('unknown ...')
    when absent, KeyError('ambiguous ...') when >1 match (I2 semantics)."""
    matches = symbol_bodies(source).get(name_path, [])
    if not matches:
        raise KeyError(f"unknown target {name_path!r}")
    if len(matches) > 1:
        raise KeyError(f"ambiguous target {name_path!r} ({len(matches)} matches)")
    return matches[0]


def body_bytes(source: bytes, name_path: str) -> bytes:
    node = unique_body(source, name_path)
    return source[node.start_byte : node.end_byte]


def _dedent_keeping_blank(normalized: str) -> list[str]:
    """Port of write.py:_dedent_keeping_blank: common margin over non-blank
    lines; a whitespace-only line keeps its characters past the margin."""
    lines = normalized.split("\n")
    margin = os.path.commonprefix(
        [line[: len(line) - len(line.lstrip(" \t"))] for line in lines if line.strip()]
    )
    return [line[len(margin):] if line.startswith(margin) else "" for line in lines]


def splice(source: bytes, start: int, end: int, code: str, indent: str = "    ") -> bytes:
    """Byte-exact port of the production splice (write.py:_splice / spike
    edit.replace_body): dominant line ending, dedent + re-indent, first line
    inherits the preserved column, I1 prefix/suffix untouched."""
    crlf = source.count(b"\r\n")
    lf_only = source.count(b"\n") - crlf
    ending = "\r\n" if crlf > lf_only else "\n"

    normalized = code.replace("\r\n", "\n").replace("\r", "\n")
    # Exact indexed body text is the identity; other text is dedented relative
    # code. Both rules synced with write.py:_splice (bug 914582b).
    # Raw bytes, NOT normalized: a CR->LF edit inside a string literal is a
    # real change (Codex r3). Byte-identical text is the identity even where
    # the relative rule would have re-indented a multi-line string literal.
    if code.encode("utf-8") == source[start:end]:
        return source
    lines = _dedent_keeping_blank(normalized)

    line_start = source.rfind(b"\n", 0, start) + 1
    prefix_ws = source[line_start:start]
    if prefix_ws.strip():
        prefix_ws = indent.encode("utf-8")  # `def f(): pass` style body
    # Empty continuation lines keep ZERO trailing whitespace (bug 0104751);
    # synced byte-for-byte with write.py:_splice (the agreement test pins it).
    continuation = [
        prefix_ws + line.encode("utf-8") if line else b"" for line in lines[1:]
    ]
    spliced = lines[0].encode("utf-8")
    if continuation:
        eol = ending.encode("utf-8")
        spliced += eol + eol.join(continuation)
    return source[:start] + spliced + source[end:]


def i1_holds(source: bytes, start: int, end: int, out: bytes) -> bool:
    """B0 i1_holds semantics: prefix at the same offset, suffix at the
    shifted offset (a splice changes file length)."""
    if out[:start] != source[:start]:
        return False
    suffix_len = len(source) - end
    return out[len(out) - suffix_len :] == source[end:]


def validate_ok(source: bytes) -> bool:
    """ERROR/MISSING scan (spike validate semantics): True iff clean parse."""
    stack = [parse(source).root_node]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            return False
        stack.extend(node.children)
    return True


def has_docstring(source: bytes, name_path: str) -> bool:
    """True iff the body's first statement is a string literal expression."""
    body = unique_body(source, name_path)
    named = body.named_children
    if not named or named[0].type != "expression_statement":
        return False
    expr = named[0].named_children
    return bool(expr) and expr[0].type in ("string", "concatenated_string")


def apply_seed(data: bytes, find: str, replace: str) -> bytes:
    """Apply a seeded-defect transform; the find string must occur exactly
    once (deterministic, verified at setup AND at score)."""
    needle = find.encode("utf-8")
    if data.count(needle) != 1:
        raise ValueError(f"seed find string occurs {data.count(needle)} times (need 1): {find!r}")
    return data.replace(needle, replace.encode("utf-8"))


def changed_bodies(before: bytes, after: bytes) -> tuple[set[str], bool]:
    """(name_paths whose body bytes differ, defs_added_or_removed).
    Generalized B0 detect_wrong_target input: compares the full symbol map,
    so nested defs and methods are covered, not just top-level functions."""
    sb = symbol_bodies(before)
    fb = symbol_bodies(after)
    if set(sb) != set(fb):
        return set(), True
    changed = set()
    for np, nodes in sb.items():
        other = fb[np]
        if len(nodes) != len(other):
            return set(), True
        for a, b in zip(nodes, other):
            if before[a.start_byte : a.end_byte] != after[b.start_byte : b.end_byte]:
                changed.add(np)
                break
    return changed, False


# ---------------------------------------------------------------------------
# M3 new-op replay helpers (dogfood re-run, m3-tests.md §7 / m3.md §3.2–3.3).
#
# These mirror the ENGINE semantics in src/zhao/write_ops.py and
# src/zhao/rename.py byte-for-byte, but stay independent of zhao code.
# They are strictly ADDITIVE: every M2 helper above is left byte-identical so
# the frozen M2 selftest and historical results remain reproducible.
# ---------------------------------------------------------------------------


def _ending(source: bytes) -> str:
    """Dominant line ending (write_ops._ending / write._splice rule)."""
    crlf = source.count(b"\r\n")
    lf_only = source.count(b"\n") - crlf
    return "\r\n" if crlf > lf_only else "\n"


def symbol_definitions(source: bytes) -> dict[str, list]:
    """name_path -> [WHOLE definition nodes] (decorators included).

    ``symbol_bodies`` above returns body blocks (replace_body's splice range);
    insert_adjacent/delete use the full definition range that the language
    pack records as ``start_byte``/``end_byte`` (packs/python.py:81-82)."""
    out: dict[str, list] = {}

    def visit(node, scopes: tuple) -> None:
        inner = None
        if node.type == "decorated_definition":
            cand = node.child_by_field_name("definition")
            if cand is not None and cand.type in _DEF_TYPES:
                inner = cand
        elif node.type in _DEF_TYPES:
            inner = node
        if inner is not None:
            name_node = inner.child_by_field_name("name")
            body = inner.child_by_field_name("body")
            if name_node is not None and body is not None:
                name = name_node.text.decode("utf-8", "replace")
                np = "/".join(scopes + (name,))
                out.setdefault(np, []).append(node)  # whole def, incl. decorators
                new_scopes = scopes + (name,)
                for ch in node.children:
                    if ch.id == inner.id:
                        for c2 in inner.children:
                            visit(c2, new_scopes)
                    else:
                        visit(ch, new_scopes)
                return
        for ch in node.children:
            visit(ch, scopes)

    visit(parse(source).root_node, ())
    return out


def unique_def(source: bytes, name_path: str):
    """The single whole-definition node for name_path (I2 unknown/ambiguous)."""
    matches = symbol_definitions(source).get(name_path, [])
    if not matches:
        raise KeyError(f"unknown definition {name_path!r}")
    if len(matches) > 1:
        raise KeyError(f"ambiguous definition {name_path!r} ({len(matches)} matches)")
    return matches[0]


def def_keys(source: bytes) -> set[str]:
    """The set of whole-definition name_paths (def add/remove detection)."""
    return set(symbol_definitions(source))


def insert_adjacent(
    source: bytes, name_path: str, position: str, code: str
) -> bytes:
    """Byte-exact port of write_ops._insert_adjacent_on's splice."""
    node = unique_def(source, name_path)
    if position not in ("before", "after"):
        raise ValueError(f"bad insert position {position!r}")
    eol = _ending(source).encode("utf-8")
    normalized = textwrap.dedent(code.replace("\r\n", "\n").replace("\r", "\n"))
    if not normalized.endswith("\n"):
        normalized += "\n"
    line_start = source.rfind(b"\n", 0, node.start_byte) + 1
    indent_ws = source[line_start : node.start_byte]
    if indent_ws.strip():
        indent_ws = b""
    prefix = indent_ws.decode("utf-8")
    lines = normalized.split("\n")[:-1]
    # Empty inserted lines keep ZERO trailing whitespace (bug 2b74ace);
    # synced byte-for-byte with write_ops._insert_adjacent_on (the agreement
    # test pins it, mirroring the splice port's bug 0104751 rule).
    body = (
        "\n".join(prefix + ln if ln else "" for ln in lines) + "\n"
    ).encode("utf-8")
    if eol == b"\r\n":
        body = body.replace(b"\n", b"\r\n")
    if position == "before":
        point = line_start
        insert = body + eol
    else:
        nl = source.find(b"\n", node.end_byte)
        point = nl + 1 if nl != -1 else len(source)
        insert = eol + body
    return source[:point] + insert + source[point:]


def delete_definition(source: bytes, name_path: str) -> bytes:
    """Byte-exact port of write_ops._delete_on's splice (callers already
    checked by the engine before the logged apply succeeded)."""
    node = unique_def(source, name_path)
    start, end = node.start_byte, node.end_byte
    eol = _ending(source).encode("utf-8")
    nl = source.find(b"\n", end)
    stop = nl + 1 if nl != -1 else len(source)
    line_start = source.rfind(b"\n", 0, start) + 1
    n = len(eol)
    # Whole lines only (bug c61c8fc): line start, not the token column.
    start = line_start
    if (
        line_start >= 2 * n
        and source[line_start - n : line_start] == eol
        and source[line_start - 2 * n : line_start - n] == eol
    ):
        start = line_start - n
    return source[:start] + source[stop:]


def text_edit(source: bytes, find: str, replace: str) -> bytes:
    """Byte-exact port of write_ops._text_edit_on (unique literal replacement)."""
    needle = find.encode("utf-8")
    if source.count(needle) != 1:
        raise ValueError(
            f"text_edit find occurs {source.count(needle)} times (need 1): {find!r}"
        )
    off = source.find(needle)
    return source[:off] + replace.encode("utf-8") + source[off + len(needle) :]


def rename_sites(
    state: dict[str, bytes],
    sites: list[dict],
    new_name: str,
    old_name: str | None = None,
) -> dict[str, bytes]:
    """Multi-file identifier splice from the logged ``sites`` payload.

    Mirrors rename._splice_sites: reverse-offset replacement per file over the
    exact IDENTIFIER ranges the engine logged. When ``old_name`` is supplied,
    each range's current bytes are checked (with a bounded shifted-offset
    fallback) so a prior same-run edit cannot silently corrupt a replay."""
    out = dict(state)
    new = new_name.encode("utf-8")
    old = old_name.encode("utf-8") if old_name else None
    for f in sorted({s["file"] for s in sites}):
        if f not in out:
            raise KeyError(f"rename site file outside baseline: {f}")
        src = out[f]
        fsites = sorted(
            (s for s in sites if s["file"] == f),
            key=lambda s: s["start_byte"], reverse=True,
        )
        for s in fsites:
            sb, eb = s["start_byte"], s["end_byte"]
            if old is not None and src[sb : eb] != old:
                window = max(64, len(old) * 4)
                lo, hi = max(0, sb - window), min(len(src), eb + window)
                found = src.find(old, lo, hi)
                if found < 0:
                    raise ValueError(
                        f"rename site {f}:{sb}-{eb} no longer holds {old!r}"
                    )
                sb, eb = found, found + len(old)
            src = src[:sb] + new + src[eb:]
        out[f] = src
    return out


def batch_ops(source: bytes, path: str, ops: list[dict]) -> bytes:
    """Sequential replay of apply_batch's op list against the evolving source.

    Mirrors write_ops._run_op / preview_batch: each op re-resolves its target
    from the CURRENT bytes (fresh parse), so shifted offsets are handled."""
    current = source
    for op in ops:
        kind = op.get("op")
        if kind == "replace_body":
            node = unique_body(current, op.get("name_path", ""))
            current = splice(
                current, node.start_byte, node.end_byte,
                op.get("code", ""), op.get("indent", "    "),
            )
        elif kind == "insert_adjacent":
            current = insert_adjacent(
                current, op.get("name_path", ""), op.get("position", ""),
                op.get("code", ""),
            )
        elif kind == "delete":
            current = delete_definition(current, op.get("name_path", ""))
        elif kind == "text_edit":
            current = text_edit(current, op.get("find", ""), op.get("replace", ""))
        else:
            raise ValueError(f"unknown batch op {kind!r}")
    return current