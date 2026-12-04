"""Issue #203: Go type declarations are addressable symbols with type refs."""

from collections import Counter

from zhao.graph import init_schema, open_graph
from zhao.indexer import index_repo
from zhao.packs import get_pack
from zhao.read import Repo, impact, inspect_symbol, outline
from zhao.rename import preview_rename
from zhao.write_ops import preview_delete

SHAPES = b"""package main

type Box struct {
	N int
}

func NewBox() *Box {
	return &Box{N: 1}
}

func Sum(b *Box) int {
	return b.N
}

func (b *Box) Inc() {
	b.N++
}

type Shape interface {
	Area() float64
}

func Use(s Shape) float64 {
	return s.Area()
}

type ID string

func Label(id ID) ID {
	return id
}

type Inner struct{}

type Outer struct {
	I Inner
}
"""

def _extract(source: bytes):
    pack = get_pack("go")
    return pack.extract(pack.parse(source), source)


def _rows(repo, query, params=None):
    result = repo.graph.conn.execute(query, params or {})
    out = []
    while result.has_next():
        out.append(result.get_next())
    return out


def _index(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "shapes.go").write_bytes(SHAPES)
    g = open_graph(tmp_path / "store")
    init_schema(g)
    index_repo(root, g)
    return Repo(graph=g, root=root)


def test_type_declarations_are_symbols_with_ranges():
    symbols, refs, _ = _extract(SHAPES)

    kinds = {s.name_path: s.kind for s in symbols}
    assert kinds["Box"] == "struct"
    assert kinds["Shape"] == "interface"
    assert kinds["ID"] == "type"
    assert kinds["Box/Inc"] == "method"

    box = next(s for s in symbols if s.name_path == "Box")
    assert SHAPES[box.start_byte : box.end_byte] == b"Box struct {\n\tN int\n}"
    assert SHAPES[box.body_start : box.body_end] == b"struct {\n\tN int\n}"

    # The type_spec name is a definition site, never a ref.
    name_end = box.start_byte + len(b"Box")
    assert not [
        r for r in refs
        if (r.start_byte, r.end_byte) == (box.start_byte, name_end)
    ]


def test_type_name_references_become_refs():
    _, refs, _ = _extract(SHAPES)

    box_refs = [r for r in refs if r.target_name == "Box"]
    assert len(box_refs) == 4  # return type, composite literal, param, receiver
    assert Counter(r.in_symbol for r in box_refs) == Counter(
        {"NewBox": 2, "Sum": 1, "Box/Inc": 1}
    )
    assert {r.kind for r in box_refs} == {"call"}

    shape_refs = [r for r in refs if r.target_name == "Shape"]
    assert len(shape_refs) == 1
    assert shape_refs[0].in_symbol == "Use"

    id_refs = [r for r in refs if r.target_name == "ID"]
    assert len(id_refs) == 2  # parameter and result type
    assert {r.in_symbol for r in id_refs} == {"Label"}


def test_type_refs_resolve_to_the_type_symbol(tmp_path):
    repo = _index(tmp_path)

    box = inspect_symbol(repo, "Box", "shapes.go")
    assert box is not None
    assert box["kind"] == "struct"

    rows = _rows(
        repo,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.target_name = 'Box' "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN r.file, enc.name_path, s.name_path",
    )
    assert Counter(tuple(r) for r in rows) == Counter(
        {
            ("shapes.go", "NewBox", "Box"): 2,
            ("shapes.go", "Sum", "Box"): 1,
            ("shapes.go", "Box/Inc", "Box"): 1,
        }
    )
    assert _rows(
        repo,
        "MATCH (r:Ref) WHERE r.target_name = 'Box' AND r.resolved = false "
        "RETURN count(r)",
    )[0][0] == 0

    for target in ("Shape", "ID"):
        hits = _rows(
            repo,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.target_name = $t "
            "RETURN s.name_path",
            {"t": target},
        )
        assert hits and all(row[0] == target for row in hits)


def test_field_type_reference_names_the_owning_struct(tmp_path):
    repo = _index(tmp_path)

    assert impact(repo, "Inner", 2) == [["Outer"]]


def test_type_outline_is_addressable(tmp_path):
    repo = _index(tmp_path)
    names = {s["name_path"] for s in outline(repo, "shapes.go")}
    assert {"Box", "Shape", "ID", "Box/Inc"} <= names


def test_type_rename_rewrites_definition_and_uses(tmp_path):
    repo = _index(tmp_path)

    preview = preview_rename(repo, "shapes.go", "Box", "Crate")
    assert preview.ok, preview.error_code

    shapes = preview.new_sources["shapes.go"]
    assert b"type Crate struct" in shapes
    assert b"func (b *Crate) Inc()" in shapes
    assert b"*Crate" in shapes and b"&Crate{" in shapes
    assert b"*Box" not in shapes



def test_type_delete_is_addressed_not_unknown(tmp_path):
    repo = _index(tmp_path)

    delete = preview_delete(repo, "shapes.go", "Box")
    # Box has resolved users, so deletion is correctly refused as has_callers
    # (the issue's symptom was the earlier unknown_target refusal).
    assert delete.error_code == "has_callers"
    assert delete.callers
