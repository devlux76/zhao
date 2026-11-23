"""TS resolution freshness — docs/specs/m1.2.md §5 + §6.

Rename/delete of an importee must refresh skipped importers: no stale
resolved=true flags, no orphan USES edges. Invariants after ANY index run:
every USES target exists; every resolved ref has a USES edge.

Hermetic: tmp_path repos/stores only; no network.
"""

import pytest

from glyphon.graph import init_schema, open_graph
from glyphon.indexer import index_repo
from m1.conftest import rows

UTIL_RENAMED_BYTES = (
    b"export function helper2(x: number): number { return x + 1; }\n"
    b"export class Calc { double(x: number) { return helper2(x) * 2; } }\n"
)


def _uses(g):
    return rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) "
        "RETURN r.file, r.target_name, s.file, s.name_path ORDER BY r.file, r.target_name",
    )


def _assert_resolution_invariants(g):
    """m1.2.md §5: every USES target exists; every resolved ref has USES."""
    resolved = {r[0] for r in rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN r.id")}
    with_uses = {r[0] for r in rows(g, "MATCH (r:Ref)-[:USES]->() RETURN DISTINCT r.id")}
    assert resolved == with_uses
    # every USES edge lands on an existing Symbol node (no dangling targets)
    assert rows(g, "MATCH ()-[e:USES]->() RETURN count(e)")[0][0] == rows(
        g, "MATCH (:Ref)-[e:USES]->(:Symbol) RETURN count(e)"
    )[0][0]


@pytest.fixture
def indexed_ts(tsproj, store_path):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(tsproj, g)
    return g


def test_initial_index_resolves_with_invariants(indexed_ts):
    assert rows(
        indexed_ts, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)"
    )[0][0] == 3
    _assert_resolution_invariants(indexed_ts)


def test_rename_target_refreshes_importer(tsproj, store_path):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(tsproj, g)
    assert rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)")[0][0] == 3

    (tsproj / "util.ts").write_bytes(UTIL_RENAMED_BYTES)
    report = index_repo(tsproj, g)

    assert report.indexed == 1
    assert report.skipped == 3
    # skipped app.ts refreshed: no stale resolved=true at the gone symbol
    assert rows(
        g, "MATCH (r:Ref) WHERE r.file = 'app.ts' RETURN r.resolved ORDER BY r.start_byte"
    ) == [[False], [False]]
    # util.ts's own ref re-resolves to the renamed same-file target
    assert _uses(g) == [["util.ts", "helper2", "util.ts", "helper2"]]
    _assert_resolution_invariants(g)


def test_delete_importee_resets_refs(tsproj, store_path):
    g = open_graph(store_path)
    init_schema(g)
    index_repo(tsproj, g)
    assert rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)")[0][0] == 3

    (tsproj / "util.ts").unlink()
    report = index_repo(tsproj, g)

    assert report.removed == 1
    assert rows(g, "MATCH (f:File {path: 'util.ts'}) RETURN count(f)")[0][0] == 0
    # app.ts refs live on in their own file, honestly unresolved
    assert rows(
        g, "MATCH (r:Ref) WHERE r.file = 'app.ts' RETURN r.resolved ORDER BY r.start_byte"
    ) == [[False], [False]]
    assert _uses(g) == []  # no orphan USES anywhere
    _assert_resolution_invariants(g)


def test_noop_reindex_keeps_resolution(indexed_ts, tsproj):
    report = index_repo(tsproj, indexed_ts)

    assert report.indexed == 0
    assert report.skipped == 4
    assert report.removed == 0
    assert rows(
        indexed_ts, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)"
    )[0][0] == 3
    _assert_resolution_invariants(indexed_ts)