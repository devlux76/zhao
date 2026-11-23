"""Resolution contract tests — docs/specs/m1-tests.md §5 (m1.md §3.5).

Conservative resolution: rule 0 local-binding shadow first, same-file
uniqueness, from-imports, else unresolved-and-kept. Corpus cases check
zero false positives and >=90% recall against conftest ground truth.
"""

import hashlib

import pytest

from glyphon.graph import init_schema, open_graph, replace_file, resolve_ref
from glyphon.indexer import index_repo
from glyphon.packs import get_pack
from m1.conftest import rows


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


@pytest.fixture
def graph(store_path):
    g = open_graph(store_path)
    init_schema(g)
    return g


@pytest.fixture
def indexed(proj, store_path):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(proj, g)
    return g


def test_same_file_unique(graph, fixture_sources):
    source = fixture_sources["pkg/core.py"]
    _replace(graph, "pkg/core.py", source)

    ref = _ref(source, "helper", "Calc/double")
    assert resolve_ref(graph, "pkg/core.py", ref) == _symbol_id(graph, "pkg/core.py", "helper")


def test_from_import_cross_file(graph, fixture_sources):
    _replace(graph, "pkg/core.py", fixture_sources["pkg/core.py"])
    source = fixture_sources["app.py"]
    _replace(graph, "app.py", source)

    ref = _ref(source, "helper", "main")
    assert resolve_ref(graph, "app.py", ref) == _symbol_id(graph, "pkg/core.py", "helper")


def test_ambiguous_same_file(graph, fixture_sources):
    source = fixture_sources["dupe.py"]
    _replace(graph, "dupe.py", source)

    assert resolve_ref(graph, "dupe.py", _ref(source, "twin", "caller")) is None


def test_local_assignment_shadow(graph, fixture_sources):
    _replace(graph, "pkg/core.py", fixture_sources["pkg/core.py"])
    source = fixture_sources["app.py"]
    _replace(graph, "app.py", source)

    # helper is importable, but `helper = param_helper` inside shadow wins
    assert resolve_ref(graph, "app.py", _ref(source, "helper", "shadow")) is None


def test_parameter_shadow(graph):
    source = b"def f(helper):\n    return helper(1)\n"
    _replace(graph, "p.py", source)

    assert resolve_ref(graph, "p.py", _ref(source, "helper", "f")) is None


def test_attribute_call_never_resolved(graph, fixture_sources):
    source = fixture_sources["app.py"]
    _replace(graph, "app.py", source)

    assert resolve_ref(graph, "app.py", _ref(source, "obj.method", "uses_attr")) is None


def test_unknown_name(graph):
    source = b"nonexistent()\n"
    _replace(graph, "u.py", source)

    assert resolve_ref(graph, "u.py", _ref(source, "nonexistent", None)) is None
    # unresolved refs are kept, never dropped
    assert rows(graph, "MATCH (r:Ref) RETURN count(r)")[0][0] == 1


def test_module_rebinding(graph):
    source = b"def g():\n    pass\ng = 1\ng()\n"
    _replace(graph, "r.py", source)

    assert resolve_ref(graph, "r.py", _ref(source, "g", None)) is None


def test_zero_false_positives(indexed, ground_truth):
    resolved = {
        tuple(r)
        for r in rows(
            indexed,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
            "RETURN r.file, r.target_name, enc.name_path, s.file, s.name_path",
        )
    }
    assert resolved == {tuple(t) for t in ground_truth["resolvable"]}
    assert rows(
        indexed, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)"
    )[0][0] == len(ground_truth["resolvable"])

    unresolved = {
        tuple(r)
        for r in rows(
            indexed,
            "MATCH (r:Ref) WHERE r.resolved = false "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
            "RETURN r.file, r.target_name, enc.name_path",
        )
    }
    assert unresolved == set(ground_truth["unresolved"])


def test_recall(indexed, ground_truth):
    resolved_triples = {
        (r[0], r[1], r[2])
        for r in rows(
            indexed,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
            "RETURN r.file, r.target_name, enc.name_path",
        )
    }
    want = {(t[0], t[1], t[2]) for t in ground_truth["resolvable"]}
    recall = len(want & resolved_triples) / len(want)
    assert recall >= 0.9
