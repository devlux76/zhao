"""graph.py contract tests — docs/specs/m1-tests.md §4 (m1.md §3.3).

Ladybug schema v1: deterministic ids, single-transaction replace_file,
remove_file, resolution edges. All stores under tmp_path (hermetic).
"""

import hashlib

from glyphon.graph import (
    init_schema,
    open_graph,
    remove_file,
    replace_file,
    resolve_ref,
    set_resolved,
)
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


def _symbol_ids(g, file: str) -> dict:
    return {
        r[0]: r[1]
        for r in rows(
            g, "MATCH (s:Symbol) WHERE s.file = $f RETURN s.name_path, s.id", {"f": file}
        )
    }


def test_schema_idempotent(store_path):
    g = open_graph(store_path)
    init_schema(g)
    init_schema(g)  # second call must not raise


def test_replace_file(store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    source = fixture_sources["pkg/core.py"]

    _replace(g, "pkg/core.py", source)

    file_rows = rows(
        g,
        "MATCH (f:File {path: $p}) RETURN f.lang, f.sha256",
        {"p": "pkg/core.py"},
    )
    assert file_rows == [["python", hashlib.sha256(source).hexdigest()]]
    assert set(_symbol_ids(g, "pkg/core.py")) == {"helper", "Calc", "Calc/double"}
    assert rows(g, "MATCH (:File)-[:DEFINES]->(:Symbol) RETURN count(*)")[0][0] == 3


def test_deterministic_ids(tmp_path, fixture_sources):
    source = fixture_sources["pkg/core.py"]
    ids = []
    for name in ("s1", "s2"):
        g = open_graph(tmp_path / name)
        init_schema(g)
        _replace(g, "pkg/core.py", source)
        ids.append(_symbol_ids(g, "pkg/core.py"))

    assert ids[0] == ids[1]
    # spec-pinned formula (m1.md §3.3)
    symbols, _, _ = _extract(source)
    for s in symbols:
        expected = int.from_bytes(
            hashlib.sha256(f"pkg/core.py:{s.name_path}:{s.start_byte}".encode()).digest()[:8]
        ) & 0x7FFF_FFFF_FFFF_FFFF
        assert ids[0][s.name_path] == expected


def test_reindex_replace(store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    v1 = fixture_sources["pkg/core.py"]
    _replace(g, "pkg/core.py", v1)
    old_ids = _symbol_ids(g, "pkg/core.py")

    # changed body (helper range end moves) + one new function
    v2 = v1.replace(b"x + 1", b"x + 2") + b"\ndef extra():\n    pass\n"
    _replace(g, "pkg/core.py", v2)

    new_ids = _symbol_ids(g, "pkg/core.py")
    assert set(new_ids) == {"helper", "Calc", "Calc/double", "extra"}
    # unchanged start_byte + name_path ⇒ stable id across reindex
    assert new_ids["helper"] == old_ids["helper"]
    # no orphans: every symbol is defined by the one File node, refs replaced
    assert rows(g, "MATCH (:File)-[:DEFINES]->(:Symbol) RETURN count(*)")[0][0] == 4
    assert rows(g, "MATCH (f:File) RETURN count(f)")[0][0] == 1
    assert rows(g, "MATCH (r:Ref) RETURN count(r)")[0][0] == 1
    helper_end = rows(
        g,
        "MATCH (s:Symbol {name_path: 'helper'}) RETURN s.end_byte",
    )[0][0]
    assert v2[helper_end - 1 : helper_end] == b"2"  # new body stored, old gone


def test_remove_file(store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    _replace(g, "pkg/core.py", fixture_sources["pkg/core.py"])

    remove_file(g, "pkg/core.py")

    for query in (
        "MATCH (f:File) RETURN count(f)",
        "MATCH (s:Symbol) RETURN count(s)",
        "MATCH (r:Ref) RETURN count(r)",
        "MATCH (a)-[e:DEFINES]->(b) RETURN count(e)",
        "MATCH (a)-[e:USES]->(b) RETURN count(e)",
        "MATCH (a)-[e:IN_SYMBOL]->(b) RETURN count(e)",
    ):
        assert rows(g, query)[0][0] == 0


def test_resolved_edge(store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    _replace(g, "pkg/core.py", fixture_sources["pkg/core.py"])
    _replace(g, "app.py", fixture_sources["app.py"])

    uses = rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.file = 'app.py' "
        "RETURN r.target_name, s.file, s.name_path",
    )
    assert uses == [["helper", "pkg/core.py", "helper"]]
    assert rows(
        g, "MATCH (r:Ref) WHERE r.file = 'app.py' AND r.resolved = true RETURN count(r)"
    )[0][0] == 1


def test_unresolved_kept(store_path, fixture_sources):
    g = open_graph(store_path)
    init_schema(g)
    source = fixture_sources["dupe.py"]
    _replace(g, "dupe.py", source)

    _, refs, _ = _extract(source)
    twin_ref = [r for r in refs if r.target_name == "twin"][0]
    assert resolve_ref(g, "dupe.py", twin_ref) is None
    # ref retained with resolved=false, no USES edge invented
    assert rows(
        g, "MATCH (r:Ref) WHERE r.resolved = false RETURN r.target_name"
    ) == [["twin"]]
    assert rows(g, "MATCH (a)-[e:USES]->(b) RETURN count(e)")[0][0] == 0


def test_set_resolved_toggle(store_path, fixture_sources):
    # direct exercise of the exposed set_resolved contract function
    g = open_graph(store_path)
    init_schema(g)
    _replace(g, "dupe.py", fixture_sources["dupe.py"])
    ref_id = rows(g, "MATCH (r:Ref) RETURN r.id")[0][0]
    sym_id = rows(g, "MATCH (s:Symbol {name_path: 'twin'}) RETURN s.id LIMIT 1")[0][0]

    set_resolved(g, ref_id, sym_id)
    assert rows(g, "MATCH (r:Ref) RETURN r.resolved") == [[True]]
    set_resolved(g, ref_id, None)
    assert rows(g, "MATCH (r:Ref) RETURN r.resolved") == [[False]]
