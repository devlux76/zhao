"""Regression tests for the independent review of M1.1 (amended m1.md).

One section per probe-verified defect, in the review's priority order:
  1. remove_file must DETACH DELETE (incoming IMPORTS) + reset detached refs
  2. transaction handlers must not mask the root error with a failed ROLLBACK
  3. from-imports record BOUND names + parallel source_names (alias mapping)
  4. comprehension for-targets bind in a pseudo function-scope
  5. rule 1 is scope-aware; def + from-import conflict is unresolved
  6. incremental resolution freshness (reset + refresh affected importers)
  7. rule-0 extensions: match captures, function-scope imports, class bodies

Hermetic: tmp_path repos/stores only; no network.
"""

import hashlib

import pytest

from glyphon.graph import (
    init_schema,
    open_graph,
    remove_file,
    replace_file,
    resolve_ref,
)
from glyphon.indexer import index_repo
from glyphon.packs import ExtractedImport, ExtractedSymbol, get_pack
from glyphon.read import Repo, status
from m1.conftest import rows

M_BYTES = b"def helper(x):\n    return x\n"
A_BYTES = b"from m import helper\n\ndef main():\n    return helper(1)\n"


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
    # every USES edge lands on an existing Symbol node (no dangling targets)
    assert rows(g, "MATCH ()-[e:USES]->() RETURN count(e)")[0][0] == rows(
        g, "MATCH (:Ref)-[e:USES]->(:Symbol) RETURN count(e)"
    )[0][0]


@pytest.fixture
def graph(store_path):
    g = open_graph(store_path)
    init_schema(g)
    return g


# --- defect 1: remove_file DETACH DELETE + flag reset -----------------------


def test_remove_file_detaches_incoming_imports(graph):
    _replace(graph, "m.py", M_BYTES)
    _replace(graph, "a.py", A_BYTES)
    assert rows(graph, "MATCH ()-[e:IMPORTS]->() RETURN count(e)")[0][0] == 1

    remove_file(graph, "m.py")  # plain DELETE crashes on the incoming IMPORTS

    assert rows(graph, "MATCH (f:File {path: 'm.py'}) RETURN count(f)")[0][0] == 0
    assert rows(graph, "MATCH (s:Symbol) WHERE s.file = 'm.py' RETURN count(s)")[0][0] == 0
    assert rows(graph, "MATCH ()-[e:IMPORTS]->() RETURN count(e)")[0][0] == 0
    # the importer's ref lost its USES target: flag must be reset, not kept
    assert rows(graph, "MATCH (r:Ref) WHERE r.file = 'a.py' RETURN r.resolved") == [[False]]
    assert rows(graph, "MATCH (r:Ref)-[:USES]->() RETURN count(r)")[0][0] == 0
    _assert_resolution_invariants(graph)


def test_index_after_importee_removal(tmp_path):
    repo = _mkrepo(tmp_path, "repo", {"m.py": M_BYTES, "a.py": A_BYTES})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)
    assert rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)")[0][0] == 1

    (repo / "m.py").unlink()
    report = index_repo(repo, g)  # must not crash (masked ROLLBACK error)

    assert report.removed == 1
    assert rows(g, "MATCH (f:File {path: 'm.py'}) RETURN count(f)")[0][0] == 0
    assert rows(g, "MATCH ()-[e:IMPORTS]->() RETURN count(e)")[0][0] == 0
    assert rows(g, "MATCH (r:Ref) WHERE r.file = 'a.py' RETURN r.resolved") == [[False]]
    assert status(Repo(graph=g, root=repo))["unresolved"] == 1
    _assert_resolution_invariants(g)


# --- defect 2: transaction handlers must not mask the root error ------------


def test_replace_file_autoabort_propagates_original_error(graph):
    # Two identical symbols -> duplicate primary key mid-transaction.
    # Ladybug auto-aborts; the handler's ROLLBACK then fails with
    # "No active transaction" and must NOT mask the PK error.
    dup = ExtractedSymbol(
        name_path="f", kind="function", start_byte=0, end_byte=10,
        body_start=5, body_end=10,
    )
    with pytest.raises(RuntimeError) as ei:
        replace_file(
            graph, "x.py", "python", "0" * 64, 0, [dup, dup], [], [],
            lambda file, ref: None,
        )
    assert "No active transaction" not in str(ei.value)
    assert "primary key" in str(ei.value).lower()
    # auto-abort rolled everything back: no partial file/symbol state
    assert rows(graph, "MATCH (f:File {path: 'x.py'}) RETURN count(f)")[0][0] == 0
    assert rows(graph, "MATCH (s:Symbol) RETURN count(s)")[0][0] == 0


class _FailingConn:
    """Proxy that raises a Python-side error on one statement (txn stays live)."""

    def __init__(self, inner, needle: str):
        self._inner = inner
        self._needle = needle

    def execute(self, query, params=None):
        if self._needle in query:
            raise ValueError("probe: forced mid-transaction failure")
        return self._inner.execute(query, params)


def test_replace_file_python_error_propagates(graph):
    graph.conn = _FailingConn(graph.conn, "MERGE (f:File")
    with pytest.raises(ValueError, match="forced mid-transaction"):
        _replace(graph, "m.py", M_BYTES)
    assert rows(graph, "MATCH (f:File) RETURN count(f)")[0][0] == 0
    assert rows(graph, "MATCH (s:Symbol) RETURN count(s)")[0][0] == 0


def test_remove_file_error_propagates(graph):
    _replace(graph, "m.py", M_BYTES)
    graph.conn = _FailingConn(graph.conn, "DETACH DELETE f")
    with pytest.raises(ValueError, match="forced mid-transaction"):
        remove_file(graph, "m.py")
    # rolled back: the file is still stored
    assert rows(graph, "MATCH (f:File {path: 'm.py'}) RETURN count(f)")[0][0] == 1


# --- defect 3: from-import bound names + source_names ------------------------


def test_extract_from_import_bound_and_source_names():
    _, _, imports = _extract(b"from m import helper as h, other\n")
    assert imports == [
        ExtractedImport(
            module="m", names=["h", "other"],
            source_names=["helper", "other"], alias=None,
        )
    ]


def test_extract_plain_import_source_names_empty():
    _, _, imports = _extract(b"import m\n")
    assert imports == [ExtractedImport(module="m", names=[], source_names=[], alias=None)]


def test_aliased_from_import_resolution(tmp_path):
    a = (
        b"from m import helper as h\n"
        b"\n"
        b"def main():\n"
        b"    return h(1)\n"
        b"\n"
        b"def other():\n"
        b"    return helper(2)\n"
    )
    repo = _mkrepo(tmp_path, "repo", {"m.py": M_BYTES, "a.py": a})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)

    # the bound name h resolves to the ORIGINAL symbol m.helper
    assert _uses(g) == [["a.py", "h", "m.py", "helper"]]
    # bare helper() must NOT resolve through the aliased import
    assert rows(
        g,
        "MATCH (r:Ref) WHERE r.file = 'a.py' AND r.target_name = 'helper' "
        "RETURN r.resolved",
    ) == [[False]]
    _assert_resolution_invariants(g)


# --- defect 4: comprehension for-targets are bindings ------------------------


@pytest.mark.parametrize(
    "comp",
    [
        b"[helper(x) for helper in xs]",
        b"{helper(x) for helper in xs}",
        b"{k: helper(k) for k, helper in items}",
        b"sum(helper(x) for helper in xs)",
    ],
    ids=["listcomp", "setcomp", "dictcomp", "genexp"],
)
def test_comprehension_target_shadows(graph, comp):
    source = b"def helper(x):\n    return x\n\n" + comp + b"\n"
    _replace(graph, "c.py", source)
    ref = _ref(source, "helper", None)
    assert resolve_ref(graph, "c.py", ref) is None
    assert rows(graph, "MATCH (r:Ref) WHERE r.target_name = 'helper' RETURN r.resolved") == [
        [False]
    ]


def test_bindings_comprehension_pseudo_scope():
    from glyphon.packs.python import analyze_bindings

    pack = get_pack("python")
    source = b"[helper(x) for helper in xs]\n"
    bindings = analyze_bindings(pack.parse(source))
    scopes = [s for s in bindings.functions if "helper" in s.names]
    assert len(scopes) == 1
    assert scopes[0].start_byte == 0
    assert scopes[0].end_byte == len(source) - 1  # the comprehension itself


# --- defect 5: scope-aware rule 1 + def/from-import conflict -----------------


def test_method_does_not_preempt_from_import(tmp_path):
    a = (
        b"from m import helper\n"
        b"\n"
        b"class C:\n"
        b"    def helper(self):\n"
        b"        return 1\n"
        b"\n"
        b"def main():\n"
        b"    return helper(1)\n"
    )
    repo = _mkrepo(tmp_path, "repo", {"m.py": M_BYTES, "a.py": a})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)

    # module-level main's call resolves to m.helper, NOT the method C/helper
    assert _uses(g) == [["a.py", "helper", "m.py", "helper"]]
    _assert_resolution_invariants(g)


def test_module_call_unresolved_when_only_method_exists(graph):
    a = b"class C:\n    def helper(self):\n        return 1\n\nhelper(2)\n"
    _replace(graph, "a.py", a)
    assert resolve_ref(graph, "a.py", _ref(a, "helper", None)) is None
    assert rows(graph, "MATCH (r:Ref) RETURN r.resolved") == [[False]]


def test_def_plus_from_import_conflict_unresolved(tmp_path):
    a = b"from m import helper\n\ndef helper(x):\n    return x\n\nhelper(1)\n"
    repo = _mkrepo(tmp_path, "repo", {"m.py": M_BYTES, "a.py": a})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)

    # def-then-import rebinds the name: ambiguous => unresolved
    assert _uses(g) == []
    assert rows(g, "MATCH (r:Ref) WHERE r.file = 'a.py' RETURN r.resolved") == [[False]]
    _assert_resolution_invariants(g)


# --- defect 6: incremental resolution freshness ------------------------------


def test_reindex_rename_resets_importer(tmp_path):
    repo = _mkrepo(tmp_path, "repo", {"m.py": M_BYTES, "a.py": A_BYTES})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)
    assert rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)")[0][0] == 1

    (repo / "m.py").write_bytes(b"def helper2(x):\n    return x\n")
    report = index_repo(repo, g)

    assert report.indexed == 1
    assert report.skipped == 1
    # the skipped importer's ref was detached: resolved=false, no USES edge
    assert rows(g, "MATCH (r:Ref) WHERE r.file = 'a.py' RETURN r.resolved") == [[False]]
    assert _uses(g) == []
    assert status(Repo(graph=g, root=repo))["unresolved"] == 1
    _assert_resolution_invariants(g)


def test_reindex_kept_name_reresolves(tmp_path):
    repo = _mkrepo(tmp_path, "repo", {"m.py": M_BYTES, "a.py": A_BYTES})
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(repo, g)

    # body change only: helper keeps name_path + start_byte (stable id)
    (repo / "m.py").write_bytes(b"def helper(x):\n    return x + 1\n")
    report = index_repo(repo, g)

    assert report.indexed == 1
    assert report.skipped == 1
    # the importer's ref is correctly RE-resolved, not left flag-only
    assert rows(g, "MATCH (r:Ref) WHERE r.file = 'a.py' RETURN r.resolved") == [[True]]
    assert _uses(g) == [["a.py", "helper", "m.py", "helper"]]
    assert status(Repo(graph=g, root=repo))["unresolved"] == 0
    _assert_resolution_invariants(g)


# --- defect 7: rule-0 extensions ---------------------------------------------


def test_match_capture_shadows(graph):
    source = (
        b"def helper(x):\n"
        b"    return x\n"
        b"\n"
        b"def f(v):\n"
        b"    match v:\n"
        b"        case helper:\n"
        b"            return helper(1)\n"
    )
    _replace(graph, "s.py", source)
    assert resolve_ref(graph, "s.py", _ref(source, "helper", "f")) is None
    assert rows(
        graph,
        "MATCH (r:Ref) WHERE r.file = 's.py' AND r.target_name = 'helper' RETURN r.resolved",
    ) == [[False]]


@pytest.mark.parametrize(
    "local_import",
    [b"import os as helper", b"from m import x as helper"],
    ids=["import-alias", "from-import-alias"],
)
def test_function_scope_import_shadows(graph, local_import):
    source = (
        b"def helper(x):\n"
        b"    return x\n"
        b"\n"
        b"def f():\n"
        b"    " + local_import + b"\n"
        b"    return helper(1)\n"
    )
    _replace(graph, "s.py", source)
    assert resolve_ref(graph, "s.py", _ref(source, "helper", "f")) is None


def test_class_body_binding_shadows(graph):
    source = (
        b"def helper(x):\n"
        b"    return x\n"
        b"\n"
        b"class C:\n"
        b"    helper = 1\n"
        b"    x = helper()\n"
        b"\n"
        b"    def m(self):\n"
        b"        return helper(2)\n"
    )
    _replace(graph, "s.py", source)
    # class-body call: the class attribute shadows the module name
    assert resolve_ref(graph, "s.py", _ref(source, "helper", "C")) is None
    # precision guard: class scope does NOT leak into methods
    assert resolve_ref(graph, "s.py", _ref(source, "helper", "C/m")) == rows(
        graph, "MATCH (s:Symbol {name_path: 'helper'}) RETURN s.id"
    )[0][0]