"""Precision fixes — docs/specs/m1.2.md §5b (Python pack).

1. wildcard imports bind unknown names (function-local => rule-0 unresolved;
   module-level => rule-1 rebinding-uncertain via names=["*"])
2. added-importee refresh: a newly ADDED file must re-resolve skipped
   importers even though no IMPORTS edge existed yet
3. scope-limited conflict checks: rule-1 def+import conflict and rule-2
   from-import lookup see only imports VISIBLE in the ref's scope chain
4. walrus-in-comprehension binds the CONTAINING scope (PEP 572)

Hermetic: tmp_path repos/stores only; no network.
"""

import hashlib

import pytest

from zhao.graph import init_schema, open_graph, replace_file, resolve_ref
from zhao.indexer import index_repo
from zhao.packs import ExtractedImport, get_pack
from m1.conftest import rows

M_BYTES = b"def helper(x):\n    return x\n"
A_BYTES = b"from m import helper\n\ndef main():\n    return helper(1)\n"

LOCAL_STAR_BYTES = (
    b"def helper(x):\n"
    b"    return x\n"
    b"\n"
    b"def f():\n"
    b"    from m import *\n"
    b"    return helper(1)\n"
)

MODULE_STAR_BYTES = (
    b"from m import *\n"
    b"\n"
    b"def helper(x):\n"
    b"    return x\n"
    b"\n"
    b"helper(1)\n"
)

# f's clean call must resolve; g's local from-import shadows only g (§5b.3)
SIBLING_RULE1_BYTES = (
    b"def helper(x):\n"
    b"    return x\n"
    b"\n"
    b"def f():\n"
    b"    return helper(1)\n"
    b"\n"
    b"def g():\n"
    b"    from m import helper\n"
    b"    return helper(2)\n"
)

# no module def of helper: f must NOT resolve through g's local import (§5b.3)
SIBLING_RULE2_BYTES = (
    b"def f():\n"
    b"    return helper(1)\n"
    b"\n"
    b"def g():\n"
    b"    from m import helper\n"
    b"    return helper(2)\n"
)

# walrus y binds f (containing scope); comp for-target x stays in the comp
WALRUS_BYTES = (
    b"def y():\n"
    b"    return 1\n"
    b"\n"
    b"def x():\n"
    b"    return 2\n"
    b"\n"
    b"def g(v):\n"
    b"    return v\n"
    b"\n"
    b"def f():\n"
    b"    vals = [y for x in xs if (y := g(x))]\n"
    b"    return y() + x()\n"
)


def _extract(source: bytes):
    pack = get_pack("python")
    return pack.extract(pack.parse(source), source)


def _replace(g, path: str, source: bytes):
    symbols, refs, imports = _extract(source)
    replace_file(
        g,
        path,
        "python",
        hashlib.sha256(source).hexdigest(),
        0,
        symbols,
        refs,
        imports,
        lambda file, ref: resolve_ref(g, file, ref),
    )


def _ref(source: bytes, target: str, in_symbol):
    _, refs, _ = _extract(source)
    hits = [r for r in refs if r.target_name == target and r.in_symbol == in_symbol]
    assert len(hits) == 1
    return hits[0]


def _symbol_id(g, file: str, name_path: str) -> int:
    found = rows(
        g,
        "MATCH (s:Symbol) WHERE s.file = $f AND s.name_path = $n RETURN s.id",
        {"f": file, "n": name_path},
    )
    assert len(found) == 1
    return found[0][0]


def _mkrepo(tmp_path, name: str, sources: dict):
    root = tmp_path / name
    for rel, data in sources.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


def _uses(g):
    return rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) "
        "RETURN r.file, r.target_name, s.file, s.name_path ORDER BY r.file, r.target_name",
    )


def _assert_resolution_invariants(g):
    """m1.md §3.4: no resolved=true ref lacks USES; no USES without a target."""
    resolved = {r[0] for r in rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN r.id")}
    with_uses = {r[0] for r in rows(g, "MATCH (r:Ref)-[:USES]->() RETURN DISTINCT r.id")}
    assert resolved == with_uses
    assert rows(g, "MATCH ()-[e:USES]->() RETURN count(e)")[0][0] == rows(
        g, "MATCH (:Ref)-[e:USES]->(:Symbol) RETURN count(e)"
    )[0][0]


@pytest.fixture
def graph(store_path):
    g = open_graph(store_path)
    init_schema(g)
    return g


# --- §5b.1 wildcard imports ---------------------------------------------------


def test_wildcard_import_recorded():
    _, _, imports = _extract(b"from m import *\n")
    assert imports == [
        ExtractedImport(module="m", names=["*"], source_names=["*"], alias=None)
    ]


def test_function_local_star_import_shadows(graph):
    _replace(graph, "s.py", LOCAL_STAR_BYTES)

    # the star import binds unknown names in f: helper may be shadowed
    assert resolve_ref(graph, "s.py", _ref(LOCAL_STAR_BYTES, "helper", "f")) is None
    assert rows(
        graph,
        "MATCH (r:Ref) WHERE r.file = 's.py' AND r.target_name = 'helper' RETURN r.resolved",
    ) == [[False]]


def test_module_level_star_import_blocks_same_file(graph):
    _replace(graph, "s.py", MODULE_STAR_BYTES)

    # rule-1 conflict check must see names=["*"]: rebinding-uncertain
    assert resolve_ref(graph, "s.py", _ref(MODULE_STAR_BYTES, "helper", None)) is None
    assert rows(
        graph,
        "MATCH (r:Ref) WHERE r.file = 's.py' AND r.target_name = 'helper' RETURN r.resolved",
    ) == [[False]]


# --- §5b.2 added-importee refresh ----------------------------------------------


def test_added_importee_refreshes_skipped_importer(tmp_path):
    repo = _mkrepo(tmp_path, "repo", {"a.py": A_BYTES})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)

    # importer alone: m.py absent => unresolved, no IMPORTS edge yet
    assert rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)")[0][0] == 0
    assert rows(g, "MATCH ()-[e:IMPORTS]->() RETURN count(e)")[0][0] == 0
    before = (repo / "a.py").read_bytes()

    (repo / "m.py").write_bytes(M_BYTES)
    report = index_repo(repo, g)

    assert report.indexed == 1
    assert report.skipped == 1  # importer NOT rewritten...
    assert (repo / "a.py").read_bytes() == before  # ...bytes untouched
    # ...yet its ref must now resolve (no IMPORTS edge existed to select it)
    assert rows(g, "MATCH (r:Ref) WHERE r.file = 'a.py' RETURN r.resolved") == [[True]]
    assert _uses(g) == [["a.py", "helper", "m.py", "helper"]]
    _assert_resolution_invariants(g)


# --- §5b.3 scope-limited conflict checks ----------------------------------------


def test_sibling_local_import_does_not_block_rule1(tmp_path):
    repo = _mkrepo(tmp_path, "repo", {"s.py": SIBLING_RULE1_BYTES})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)

    # f's unique module def resolves; g's local import is invisible to f
    assert _uses(g) == [["s.py", "helper", "s.py", "helper"]]
    assert rows(
        g,
        "MATCH (r:Ref) WHERE r.file = 's.py' AND r.target_name = 'helper' "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN enc.name_path, r.resolved ORDER BY enc.name_path",
    ) == [["f", True], ["g", False]]
    _assert_resolution_invariants(g)


def test_sibling_local_import_does_not_feed_rule2(tmp_path):
    repo = _mkrepo(tmp_path, "repo", {"s.py": SIBLING_RULE2_BYTES, "m.py": M_BYTES})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)

    # f has no visible import of helper: g's local import must not resolve it.
    # g's own call IS covered by its function-local import and resolves to m.
    assert _uses(g) == [["s.py", "helper", "m.py", "helper"]]
    assert rows(
        g,
        "MATCH (r:Ref) WHERE r.file = 's.py' RETURN r.resolved ORDER BY r.start_byte",
    ) == [[False], [True]]
    _assert_resolution_invariants(g)


# --- §5b.4 walrus-in-comprehension (PEP 572) -------------------------------------


def test_walrus_in_comp_binds_containing_scope(graph):
    _replace(graph, "w.py", WALRUS_BYTES)

    # (y := g(x)) binds y in f, NOT in the comp pseudo-scope: y() is shadowed
    assert resolve_ref(graph, "w.py", _ref(WALRUS_BYTES, "y", "f")) is None
    assert rows(
        graph,
        "MATCH (r:Ref) WHERE r.file = 'w.py' AND r.target_name = 'y' RETURN r.resolved",
    ) == [[False]]


def test_comp_for_target_does_not_leak(graph):
    _replace(graph, "w.py", WALRUS_BYTES)

    # x is bound only inside the comp: the later x() in f resolves cleanly
    assert resolve_ref(graph, "w.py", _ref(WALRUS_BYTES, "x", "f")) == _symbol_id(
        graph, "w.py", "x"
    )


def test_comp_inner_call_still_resolves(graph):
    _replace(graph, "w.py", WALRUS_BYTES)

    # precision fix must not over-shadow: g(x) inside the comp stays clean
    assert resolve_ref(graph, "w.py", _ref(WALRUS_BYTES, "g", "f")) == _symbol_id(
        graph, "w.py", "g"
    )