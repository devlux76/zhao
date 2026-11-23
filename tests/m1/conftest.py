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
