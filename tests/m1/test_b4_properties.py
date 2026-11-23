"""B4 fidelity properties — docs/specs/m1.3.md §1 (M1 exit gate).

Continuous Hypothesis suites, derandomized, database=None, hermetic:

  (a) I6 round-trip at scale, Python AND TypeScript, with encoding variants
      (LF/CRLF, tabs, UTF-8 identifiers/strings/comments) against the
      independent live-tree oracles (m1.conftest.live_definitions /
      live_ts_definitions). >=50 examples per language.
  (b) Extraction invariants: duplicate name_paths both stored (ambiguity
      surfaces, never silently dropped), refs' in_symbol resolves to a
      stored symbol or None, imports' parallel arrays equal length.

Sections (c) incremental fuzz and (d) splice regression live in
m1.test_b4_fuzz (split for the 500-line hook limit); shared helpers are
in m1.b4_helpers.

These suites test EXISTING behavior; a failure is a real bug report, not a
property to weaken.
"""

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from glyphon.packs import get_pack
from glyphon.read import Repo, inspect_symbol
from m1.b4_helpers import (
    _B4_SETTINGS,
    _assert_ranges_match,
    _finalize,
    _index_single,
    _stored_ranges,
)
from m1.conftest import live_definitions, live_ts_definitions, rows
from m1.test_indexer import module_source  # reuse the M1.1 generator (extend, don't duplicate)


# --- (a) I6 round-trip at scale ----------------------------------------------


@st.composite
def py_variant_source(draw):
    """M1.1 module generator × encoding variants: UTF-8 identifier rename,
    module docstring, comments outside bodies and body-adjacent (leading)
    comments, trailing UTF-8 comments, tabs, CRLF."""
    text = draw(module_source()).decode("utf-8")
    names = sorted(set(re.findall(r"\b(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)", text)))
    if names and draw(st.booleans()):
        victim = draw(st.sampled_from(names))
        text = re.sub(rf"\b{re.escape(victim)}\b", victim + "_café", text)
    lines = text.rstrip("\n").split("\n")
    if draw(st.booleans()):
        lines.insert(0, '"""Módulo docstring: café, naïve, 日本語."""')
    out: list[str] = []
    for ln in lines:
        stripped = ln.lstrip()
        indent = ln[: len(ln) - len(stripped)]
        if stripped.startswith(("def ", "class ")) and stripped.endswith(":"):
            out.append(ln)
            if draw(st.booleans()):
                # leading body comment: OUTSIDE the body block (probed), so
                # the oracle and the pack must agree it is not body bytes
                out.append(indent + "    # body-adjacent: 日本語")
            continue
        if indent == "" and stripped.startswith(("def ", "class ", "@")) and draw(st.booleans()):
            out.append("# top-level note: naïve")
        if stripped.startswith("return ") and draw(st.booleans()):
            ln = ln + "  # fin: café"
        elif stripped.startswith("return ") and draw(st.booleans()):
            # UTF-8 string literal INSIDE a body (still valid Python)
            ln = indent + 'return "café naïve 日本語"'
        out.append(ln)
    return _finalize(draw, out)


TS_RESERVED = {
    "break", "case", "catch", "class", "const", "continue", "debugger",
    "default", "delete", "do", "else", "enum", "export", "extends", "false",
    "finally", "for", "function", "if", "import", "in", "instanceof", "new",
    "null", "return", "super", "switch", "this", "throw", "true", "try",
    "typeof", "var", "void", "while", "with", "as", "implements", "interface",
    "let", "package", "private", "protected", "public", "static", "yield",
    "await", "async", "abstract", "boolean", "number", "string", "any",
    "unknown", "never", "object", "symbol", "bigint", "type", "declare",
    "namespace", "module", "require", "get", "set", "of", "from",
}
TS_IDENT = st.from_regex(r"[a-z][a-z0-9_]{0,7}", fullmatch=True).filter(
    lambda s: s not in TS_RESERVED
)


@st.composite
def ts_module_source(draw):
    """Valid TS modules: exported functions, classes + methods, arrows
    (expression AND block bodies), non-exported function expressions,
    interfaces, type aliases, nested function declarations."""
    names = draw(st.lists(TS_IDENT, min_size=11, max_size=12, unique=True))
    it = iter(names)
    lines: list[str] = []
    if draw(st.booleans()):
        lines.append('import { dep } from "./dep";')
    f1 = next(it)
    lines.append(
        f"export function {f1}(x: number): number {{ return x + {draw(st.integers(0, 9))}; }}"
    )
    cls = next(it)
    lines.append(f"export class {cls} {{")
    m1 = next(it)
    lines.append(f"    {m1}(x: number) {{ return x + {draw(st.integers(0, 9))}; }}")
    if draw(st.booleans()):
        m2 = next(it)
        lines.append(f"    {m2}(x: number) {{ return x; }}")
    lines.append("}")
    a1 = next(it)
    lines.append(f"export const {a1} = (x: number) => x * {draw(st.integers(1, 9))};")
    a2 = next(it)
    lines.append(f"export const {a2} = (x: number) => {{ return x; }};")
    fe = next(it)
    lines.append(f"const {fe} = function (x: number) {{ return x; }};")
    ifc = next(it)
    lines.append(f"export interface {ifc} {{ area(): number; }}")
    typ = next(it)
    lines.append(f"export type {typ} = string;")
    outer, inner = next(it), next(it)
    lines.append(f"export function {outer}(x: number) {{")
    if draw(st.booleans()):
        # UTF-8 string literal inside a function body (valid TS)
        lines.append('    const utf8str = "café naïve 日本語";')
    lines.append(f"    function {inner}(y: number) {{ return y; }}")
    lines.append(f"    return {inner}(x);")
    lines.append("}")
    try:
        extra = next(it)
    except StopIteration:
        extra = None
    if extra is not None and draw(st.booleans()):
        lines.append(f"export function {extra}(x: number) {{ return x; }}")
    return ("\n".join(lines) + "\n").encode("utf-8")


@st.composite
def ts_variant_source(draw):
    """ts_module_source × the same encoding variants as Python."""
    text = draw(ts_module_source()).decode("utf-8")
    names = sorted(
        set(re.findall(r"\b(?:function|class|const|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)", text))
    )
    if names and draw(st.booleans()):
        victim = draw(st.sampled_from(names))
        text = re.sub(rf"\b{re.escape(victim)}\b", victim + "_café", text)
    lines = text.rstrip("\n").split("\n")
    out: list[str] = []
    for ln in lines:
        stripped = ln.lstrip()
        indent = ln[: len(ln) - len(stripped)]
        if indent == "" and stripped and draw(st.booleans()):
            out.append("// top-level note: naïve")
        if stripped.endswith(";") and draw(st.booleans()):
            out.append(ln + "  // fin: café")
        else:
            out.append(ln)
            if stripped.endswith("{") and draw(st.booleans()):
                out.append(indent + "    // body-adjacent: 日本語")
    return _finalize(draw, out)


@given(source=py_variant_source(), uid=st.uuids())
@settings(max_examples=60, **_B4_SETTINGS)
def test_i6_roundtrip_python_at_scale(tmp_path, source, uid):
    _, g = _index_single(tmp_path, uid, "m.py", source)
    _assert_ranges_match(source, _stored_ranges(g, "m.py"), live_definitions(source))


@given(source=ts_variant_source(), uid=st.uuids())
@settings(max_examples=60, **_B4_SETTINGS)
def test_i6_roundtrip_typescript_at_scale(tmp_path, source, uid):
    _, g = _index_single(tmp_path, uid, "m.ts", source)
    _assert_ranges_match(source, _stored_ranges(g, "m.ts"), live_ts_definitions(source))


# --- (b) extraction invariants -----------------------------------------------


@st.composite
def py_dup_module(draw):
    """Modules with POSSIBLY DUPLICATE names (small pool, drawn with
    replacement), nested defs, aliased imports, module-level calls."""
    n = draw(st.integers(min_value=3, max_value=5))
    names = draw(st.lists(st.sampled_from(["alpha", "beta", "gamma"]), min_size=n, max_size=n))
    lines = ["import sys as s", "from os import path as p, getcwd"]
    for i, nm in enumerate(names):
        if draw(st.booleans()):
            lines.append("@dec")
        lines.append(f"def {nm}(x):")
        lines.append(f"    return x + {i}")
        if draw(st.booleans()):
            lines.append(f"    def inner_{i}():")
            lines.append(f"        return {nm}(1)")
    if draw(st.booleans()):
        lines.append("class Box:")
        lines.append("    def m(self):")
        lines.append("        return alpha(1)")
    lines.append("alpha(99)")
    return ("\n".join(lines) + "\n").encode("utf-8")


@st.composite
def ts_dup_module(draw):
    n = draw(st.integers(min_value=3, max_value=5))
    names = draw(st.lists(st.sampled_from(["alpha", "beta", "gamma"]), min_size=n, max_size=n))
    lines = ['import { a as b, c } from "./m";', 'import d0 from "./d";']
    for i, nm in enumerate(names):
        lines.append(f"export function {nm}(x: number) {{ return x + {i}; }}")
    if draw(st.booleans()):
        lines.append("export const arrow = (x: number) => alpha(x);")
    lines.append("export class Box { m() { return alpha(1); } }")
    lines.append("alpha(99);")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _check_extraction_invariants(tmp_path, uid, source: bytes, rel: str, lang: str, oracle):
    repo, g = _index_single(tmp_path, uid, rel, source)
    pack = get_pack(lang)
    symbols, refs, imports = pack.extract(pack.parse(source), source)

    # imports' parallel arrays equal length
    for imp in imports:
        assert len(imp.names) == len(imp.source_names)

    # name_paths unique-or-both-stored: the stored multiset equals the
    # oracle's — duplicates are never silently dropped
    stored = _stored_ranges(g, rel)
    expected = oracle(source)
    assert {k: len(v) for k, v in stored.items()} == {k: len(v) for k, v in expected.items()}
    assert stored == expected

    # duplicates surface as ambiguity (I2), never a silent pick
    repo_obj = Repo(graph=g, root=repo)
    for np, ranges in stored.items():
        if len(ranges) > 1:
            with pytest.raises(ValueError, match="ambiguous"):
                inspect_symbol(repo_obj, np)

    # refs' in_symbol resolves to a stored symbol or None
    for r in refs:
        if r.in_symbol is None:
            cnt = rows(
                g,
                "MATCH (r:Ref)-[e:IN_SYMBOL]->() WHERE r.file = $f AND r.start_byte = $sb "
                "RETURN count(e)",
                {"f": rel, "sb": r.start_byte},
            )[0][0]
            assert cnt == 0
        else:
            assert r.in_symbol in stored
            cnt = rows(
                g,
                "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) "
                "WHERE r.file = $f AND r.start_byte = $sb AND s.name_path = $np "
                "AND s.start_byte <= r.start_byte AND r.end_byte <= s.end_byte "
                "RETURN count(s)",
                {"f": rel, "sb": r.start_byte, "np": r.in_symbol},
            )[0][0]
            assert cnt >= 1


@given(source=py_dup_module(), uid=st.uuids())
@settings(max_examples=50, **_B4_SETTINGS)
def test_extraction_invariants_python(tmp_path, source, uid):
    _check_extraction_invariants(tmp_path, uid, source, "m.py", "python", live_definitions)


@given(source=ts_dup_module(), uid=st.uuids())
@settings(max_examples=50, **_B4_SETTINGS)
def test_extraction_invariants_typescript(tmp_path, source, uid):
    _check_extraction_invariants(tmp_path, uid, source, "m.ts", "typescript", live_ts_definitions)