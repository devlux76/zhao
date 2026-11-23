"""graph (Ladybug embedded) smoke tests — docs/specs/m0-tests.md §5.

Covers: schema + upsert, impact layers (users-of-users, deduplicated),
depth bound, unknown-endpoint guard, cycle dedup. All stores live under
tmp_path (hermetic, no server).

Note: the contract exposes no explicit symbol-query function, so
"symbol queryable" is exercised through add_use + impact.
"""

import pytest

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


def test_unknown_caller_raises(tmp_db):
    g = open_graph(tmp_db)
    init_schema(g)
    _upsert(g, "add", 0)
    # caller was never upserted: loud ValueError naming it, no silent no-op
    with pytest.raises(ValueError, match="ghost"):
        add_use(g, "ghost", "add")


def test_unknown_callee_raises(tmp_db):
    g = open_graph(tmp_db)
    init_schema(g)
    _upsert(g, "add", 0)
    # callee was never upserted: loud ValueError naming it, no silent no-op
    with pytest.raises(ValueError, match="ghost"):
        add_use(g, "add", "ghost")


def test_cycle_dedup(tmp_db):
    g = open_graph(tmp_db)
    init_schema(g)
    _upsert(g, "a", 0)
    _upsert(g, "b", 40)
    add_use(g, "a", "b")
    add_use(g, "b", "a")

    # a<->b cycle: terminates; start (b) is never re-listed as its own user
    assert impact(g, "b", 5) == [["a"]]
