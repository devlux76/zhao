"""Independent tree-sitter oracle for the M2.3 dogfood scorer.

Ported in STYLE from eval/b0/runner.py (top_level_bodies / i1_holds /
replay), generalized to slash-delimited name_paths ("Class/method",
"outer/inner") and extended with the production splice semantics
(write.py:_splice is itself a port of the frozen spike). This module
imports NO glyphon code: ground truth must not come from the engine
under test (m2-tests.md §6, M2.3 brief).

Only Python files are scored (all dogfood tasks target .py files).
"""

from __future__ import annotations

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


def splice(source: bytes, start: int, end: int, code: str, indent: str = "    ") -> bytes:
    """Byte-exact port of the production splice (write.py:_splice / spike
    edit.replace_body): dominant line ending, dedent + re-indent, first line
    inherits the preserved column, I1 prefix/suffix untouched."""
    crlf = source.count(b"\r\n")
    lf_only = source.count(b"\n") - crlf
    ending = "\r\n" if crlf > lf_only else "\n"

    normalized = code.replace("\r\n", "\n").replace("\r", "\n")
    lines = textwrap.dedent(normalized).split("\n")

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