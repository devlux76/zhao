"""graph (Ladybug embedded) smoke tests — docs/specs/m0-tests.md §5.

Covers: schema + upsert, impact layers (users-of-users, deduplicated),
depth bound. All stores live under tmp_path (hermetic, no server).

Note: the contract exposes no explicit symbol-query function, so
"symbol queryable" is exercised through add_use + impact.
"""

from glyphon.spike.graph import (
    add_use,
    impact,
    init_schema,
    open_graph,
    upsert_symbol,
)


def _upsert(g, name, start):
    upsert_symbol(g, file="m.py", name=name, kind="function", start=start, end=start + 20)


def test_schema_and_upsert(tmp_db):
    g = open_graph(tmp_db)
    init_schema(g)
    _upsert(g, "add", 0)
    _upsert(g, "main", 40)
    add_use(g, "main", "add")

    # the upserted symbol is queryable: its user is reachable via impact
    assert impact(g, "add", 1) == [["main"]]


def test_impact_layers(tmp_db):
    g = open_graph(tmp_db)
    init_schema(g)
    for i, name in enumerate(["a", "b", "c", "d"]):
        _upsert(g, name, i * 40)
    add_use(g, "a", "b")
    add_use(g, "b", "c")
    add_use(g, "a", "d")

    # users-of-users of c: b (direct), then a; layered and deduplicated
    assert impact(g, "c", 3) == [["b"], ["a"]]


def test_depth_bound(tmp_db):
    g = open_graph(tmp_db)
    init_schema(g)
    for i, name in enumerate(["a", "b", "c", "d"]):
        _upsert(g, name, i * 40)
    add_use(g, "a", "b")
    add_use(g, "b", "c")
    add_use(g, "c", "d")

    # depth=1: only the direct-users layer; b and a excluded
    assert impact(g, "d", 1) == [["c"]]
