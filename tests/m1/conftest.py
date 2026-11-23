"""Shared fixtures for the M1.1 suite (docs/specs/m1-tests.md §1).

Hermetic: fixture repos and stores live under pytest's tmp_path only; no
network, no services. The canonical ``proj`` repo is git-initialized so
walk_repo's `git ls-files` branch is exercised; ``proj_nogit`` covers the
os.walk branch.

This module deliberately imports NO glyphon M1 code: the suite must stay
collectable (red-first) while the implementation modules are absent. The
only non-stdlib imports are pytest and tree-sitter (the I6 live-tree oracle
below is independent of the pack under test).
"""

import subprocess

import pytest
import tree_sitter_python
from tree_sitter import Language, Parser

# --- canonical fixture bytes (m1-tests.md §1) -----------------------------
# Exact code from the spec block; the 4-space markdown presentation indent
# is removed, LF line endings, one trailing newline per non-empty file.

INIT_BYTES = b""

CORE_BYTES = (
    b"def helper(x):\n"
    b"    return x + 1\n"
    b"\n"
    b"class Calc:\n"
    b"    def double(self, x):\n"
    b"        return helper(x) * 2\n"
)

APP_BYTES = (
    b"from pkg.core import helper\n"
    b"\n"
    b"def main():\n"
    b"    return helper(1)\n"
    b"\n"
    b"def shadow(param_helper):\n"
    b"    helper = param_helper\n"
    b"    return helper(2)\n"
    b"\n"
    b"def uses_attr(obj):\n"
    b"    return obj.method()\n"
)

DUPE_BYTES = (
    b"def twin():\n"
    b"    return 1\n"
    b"\n"
    b"def twin():\n"
    b"    return 2\n"
    b"\n"
    b"def caller():\n"
    b"    return twin()\n"
)

FIXTURE_SOURCES = {
    "pkg/__init__.py": INIT_BYTES,
    "pkg/core.py": CORE_BYTES,
    "app.py": APP_BYTES,
    "dupe.py": DUPE_BYTES,
}

# --- ground truth for the corpus cases (m1-tests.md §5, m1.md §3.5) -------
# Resolvable refs: (ref_file, target_name, in_symbol, target_file, target_name_path)
#   core.py Calc/double -> helper: rule 0 passes (no binding of `helper` in
#     any enclosing scope; exactly one module-level def), rule 1 unique.
#   app.py main -> helper: rule 0 passes (from-import names are step-2
#     material, not rule-0 module bindings), rule 1 zero, rule 2 from-import
#     pkg.core maps to pkg/core.py, unique symbol.
RESOLVABLE_REFS = [
    ("pkg/core.py", "helper", "Calc/double", "pkg/core.py", "helper"),
    ("app.py", "helper", "main", "pkg/core.py", "helper"),
]

# Refs that must stay unresolved: (ref_file, target_name, in_symbol)
UNRESOLVED_REFS = [
    ("app.py", "helper", "shadow"),         # rule 0: local assignment shadow
    ("app.py", "obj.method", "uses_attr"),  # attribute_call: never resolved
    ("dupe.py", "twin", "caller"),          # two module-level defs of twin
]

# Hand-verified totals for the pristine corpus.
CORPUS_TOTALS = {"files": 4, "symbols": 9, "refs": 5, "resolved": 2, "unresolved": 3}


def _write_proj(root, sources=FIXTURE_SOURCES):
    for rel, data in sources.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


@pytest.fixture
def fixture_sources() -> dict:
    """The canonical proj file bytes, keyed by repo-relative posix path."""
    return dict(FIXTURE_SOURCES)


@pytest.fixture
def ground_truth() -> dict:
    """Resolution ground truth + corpus totals for the §5 recall/precision cases."""
    return {
        "resolvable": list(RESOLVABLE_REFS),
        "unresolved": list(UNRESOLVED_REFS),
        "totals": dict(CORPUS_TOTALS),
    }


@pytest.fixture
def proj(tmp_path):
    """Canonical fixture repo WITH .git (walk_repo uses git ls-files)."""
    root = tmp_path / "proj"
    _write_proj(root)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    return root


@pytest.fixture
def proj_nogit(tmp_path):
    """Same files, no .git (walk_repo falls back to os.walk + excludes)."""
    root = tmp_path / "proj-nogit"
    _write_proj(root)
    return root


@pytest.fixture
def store_path(tmp_path):
    """Fresh embedded-graph path under tmp_path (never created here)."""
    return tmp_path / "store"


@pytest.fixture
def state_dir(tmp_path):
    """Caller-provided state dir under tmp_path (hermetic activate_repo)."""
    return tmp_path / "state"


# --- query helper ----------------------------------------------------------
# Duck-typed on the M0 Graph shape (g.conn.execute); M1 graph.py is expected
# to expose the same handle (flagged in the tester report).


def rows(g, query, params=None):
    result = g.conn.execute(query, params or {})
    out = []
    while result.has_next():
        out.append(result.get_next())
    return out


# --- I6 live-tree oracle (independent of the pack under test) --------------

_ORACLE_PARSER = Parser(Language(tree_sitter_python.language()))


def live_definitions(source: bytes) -> dict:
    """Reparse source and map name_path -> sorted list of range tuples.

    Each tuple is (start_byte, end_byte, body_start, body_end) for one
    definition, decorators included in the outer range (M0 semantics).
    Lists allow duplicate name_paths (dupe.py defines `twin` twice).
    """
    tree = _ORACLE_PARSER.parse(source)
    out: dict = {}

    def visit(node, scopes):
        outer = node
        if node.type == "decorated_definition":
            inner = node.child_by_field_name("definition")
            if inner is None:
                return
            node = inner
        if node.type in ("function_definition", "class_definition"):
            name_node = node.child_by_field_name("name")
            body = node.child_by_field_name("body")
            if name_node is not None and body is not None:
                path = "/".join(scopes + [name_node.text.decode("utf-8")])
                out.setdefault(path, []).append(
                    (outer.start_byte, outer.end_byte, body.start_byte, body.end_byte)
                )
                scopes = scopes + [name_node.text.decode("utf-8")]
        for child in node.children:
            visit(child, scopes)

    visit(tree.root_node, [])
    return {path: sorted(ranges) for path, ranges in out.items()}


# --- M1.2 canonical TS fixture (m1.2.md §6) ---------------------------------
# The three canonical files are byte-exact from the spec block (4-space
# markdown presentation indent removed, LF endings, one trailing newline).
# misc.ts is a documented EXTENSION: §6 also requires attribute_call,
# bare-"lodash" and same-name-ambiguity cases, which the canonical three
# files do not contain (flagged in the tester report). It adds no symbol
# that any canonical ref could resolve to, so the canonical ground truth
# is unaffected.

TS_UTIL_BYTES = (
    b"export function helper(x: number): number { return x + 1; }\n"
    b"export class Calc { double(x: number) { return helper(x) * 2; } }\n"
)

TS_APP_BYTES = (
    b'import { helper } from "./util";\n'
    b"export function main(): number { return helper(1); }\n"
    b"export const run = (x: number) => helper(x);\n"
    b"export function shadow(helper: number) { return helper; }\n"
)

TS_TYPES_BYTES = (
    b"export interface Shape { area(): number; }\n"
    b"export type Id = string;\n"
)

TS_MISC_BYTES = (
    b'import lodash from "lodash";\n'
    b"export function attr(obj: any) { return obj.method(); }\n"
    b"export function made() { return new Calc(); }\n"
    b"export function uses_lodash() { return lodash(); }\n"
    b"export function twin() { return 1; }\n"
    b"export function twin() { return 2; }\n"
    b"export function caller() { return twin(); }\n"
)

TS_FIXTURE_SOURCES = {
    "util.ts": TS_UTIL_BYTES,
    "app.ts": TS_APP_BYTES,
    "types.ts": TS_TYPES_BYTES,
    "misc.ts": TS_MISC_BYTES,
}

# Ground truth for the TS corpus (m1.2.md §4/§6). Resolvable refs:
# (ref_file, target_name, in_symbol, target_file, target_name_path)
#   util.ts Calc/double -> helper: rule 0 clean, rule 1 unique same-file.
#   app.ts main/run -> helper: rule 0 clean (from-import names are step-2
#     material, not rule-0 bindings; shadow's param is scope-limited to
#     shadow), rule 1 zero, rule 2 relative "./util" -> util.ts, unique.
TS_RESOLVABLE_REFS = [
    ("util.ts", "helper", "Calc/double", "util.ts", "helper"),
    ("app.ts", "helper", "main", "util.ts", "helper"),
    ("app.ts", "helper", "run", "util.ts", "helper"),
]

# Refs that must stay unresolved: (ref_file, target_name, in_symbol)
TS_UNRESOLVED_REFS = [
    ("misc.ts", "obj.method", "attr"),   # attribute_call: never resolved
    ("misc.ts", "Calc", "made"),         # new-expression call; no import, no guess
    ("misc.ts", "lodash", "uses_lodash"),  # bare specifier, no repo-root file
    ("misc.ts", "twin", "caller"),       # two module-level defs of twin
]
# NB: canonical app.ts `shadow` only RETURNS its param (no call), so it
# contributes no ref; the param-shadow resolution case uses a synthetic
# call variant in test_ts_resolve.py (flagged in the tester report).

# Hand-verified totals for the pristine TS corpus (incl. misc.ts).
TS_CORPUS_TOTALS = {"files": 4, "symbols": 14, "refs": 7, "resolved": 3, "unresolved": 4}


@pytest.fixture
def ts_fixture_sources() -> dict:
    """The canonical tsproj file bytes, keyed by repo-relative posix path."""
    return dict(TS_FIXTURE_SOURCES)


@pytest.fixture
def ts_ground_truth() -> dict:
    """TS resolution ground truth + corpus totals for the §6 cases."""
    return {
        "resolvable": list(TS_RESOLVABLE_REFS),
        "unresolved": list(TS_UNRESOLVED_REFS),
        "totals": dict(TS_CORPUS_TOTALS),
    }


@pytest.fixture
def tsproj(tmp_path):
    """Canonical tsproj repo WITHOUT .git (os.walk branch; the walk's
    node_modules exclude is load-bearing for the bare-lodash case)."""
    root = tmp_path / "tsproj"
    _write_proj(root, TS_FIXTURE_SOURCES)
    return root


# --- M1.3 B4: independent live-tree oracle for TypeScript -------------------
# Same independence contract as live_definitions above: direct tree-sitter
# parse, NO glyphon M1 imports. Semantics transcribed from m1.2.md §3:
# export wrappers included in the outer range; arrow/function-expression
# symbols named by their variable_declarator (bare declarator = outer range
# when not exported); arrow expression bodies ARE the body; interface body =
# member block; type body = the type expression.

import tree_sitter_typescript  # noqa: E402  (B4 oracle; keeps M1.1 section import-light)

_TS_ORACLE_PARSER = Parser(Language(tree_sitter_typescript.language_typescript()))

_TS_ORACLE_DECLS = (
    "function_declaration",
    "class_declaration",
    "interface_declaration",
    "type_alias_declaration",
    "method_definition",
)
_TS_ORACLE_LEX = ("lexical_declaration", "variable_declaration")
_TS_ORACLE_FUNC_VALUES = ("arrow_function", "function_expression")


def live_ts_definitions(source: bytes) -> dict:
    """Reparse TS source; name_path -> sorted (start, end, body_start, body_end).

    Lists allow duplicate name_paths (two `export function twin` defs).
    """
    tree = _TS_ORACLE_PARSER.parse(source)
    out: dict = {}

    def record(name_node, body_node, outer, scopes) -> list | None:
        if name_node is None or body_node is None:
            return None
        name = name_node.text.decode("utf-8")
        path = "/".join(scopes + [name])
        out.setdefault(path, []).append(
            (outer.start_byte, outer.end_byte, body_node.start_byte, body_node.end_byte)
        )
        return scopes + [name]

    def decl_parts(node):
        t = node.type
        if t == "function_declaration":
            return node.child_by_field_name("name"), node.child_by_field_name("body"), "function"
        if t == "class_declaration":
            return node.child_by_field_name("name"), node.child_by_field_name("body"), "class"
        if t == "method_definition":
            return node.child_by_field_name("name"), node.child_by_field_name("body"), "method"
        if t == "interface_declaration":
            return node.child_by_field_name("name"), node.child_by_field_name("body"), "interface"
        if t == "type_alias_declaration":
            return node.child_by_field_name("name"), node.child_by_field_name("value"), "type"
        return None, None, ""

    def declarator(node, outer, scopes):
        name_node = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if (
            name_node is not None
            and value is not None
            and value.type in _TS_ORACLE_FUNC_VALUES
        ):
            body = value.child_by_field_name("body")
            new_scopes = record(name_node, body, outer, scopes)
            if new_scopes is not None:
                for ch in value.children:
                    visit(ch, new_scopes)
                return
        for ch in node.children:
            visit(ch, scopes)

    def visit(node, scopes):
        t = node.type
        if t == "export_statement":
            decl = node.child_by_field_name("declaration")
            if decl is not None and decl.type in _TS_ORACLE_DECLS:
                name_node, body_node, _kind = decl_parts(decl)
                new_scopes = record(name_node, body_node, node, scopes)
                for ch in decl.children:
                    visit(ch, new_scopes if new_scopes is not None else scopes)
            elif decl is not None and decl.type in _TS_ORACLE_LEX:
                for ch in decl.children:
                    if ch.type == "variable_declarator":
                        declarator(ch, node, scopes)
            else:
                for ch in node.children:
                    visit(ch, scopes)
            return
        if t in _TS_ORACLE_DECLS:
            name_node, body_node, _kind = decl_parts(node)
            new_scopes = record(name_node, body_node, node, scopes)
            for ch in node.children:
                visit(ch, new_scopes if new_scopes is not None else scopes)
            return
        if t == "variable_declarator":
            declarator(node, node, scopes)
            return
        for ch in node.children:
            visit(ch, scopes)

    visit(tree.root_node, [])
    return {path: sorted(ranges) for path, ranges in out.items()}
