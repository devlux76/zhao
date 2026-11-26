"""M0 spike graph: Ladybug embedded smoke — schema, upsert, bounded BFS.

Contract: docs/specs/m0.md §4. Ladybug is the Kuzu successor (same Cypher
surface). impact() walks USES edges reversed: users-of-users of the named
symbol, layered by hop distance, deduplicated, bounded by depth.

Ladybug parser quirks found by probing 0.22.3: `end` is a reserved column
name (use start_byte/end_byte) and `$end` is a rejected parameter name
(use $end_byte).
"""

from dataclasses import dataclass

import ladybug


@dataclass
class Graph:
    db: ladybug.Database
    conn: ladybug.Connection


def open_graph(path: str) -> Graph:
    """Open (or create) an embedded Ladybug database at path."""
    db = ladybug.Database(path)
    return Graph(db=db, conn=ladybug.Connection(db))


def init_schema(g: Graph) -> None:
    """Create the Symbol node table and USES rel table; idempotent."""
    g.conn.execute(
        "CREATE NODE TABLE IF NOT EXISTS Symbol("
        "name STRING, file STRING, kind STRING, "
        "start_byte INT64, end_byte INT64, PRIMARY KEY(name))"
    )
    g.conn.execute("CREATE REL TABLE IF NOT EXISTS USES(FROM Symbol TO Symbol)")


def upsert_symbol(
    g: Graph, file: str, name: str, kind: str, start: int, end: int
) -> None:
    """Insert or update a symbol keyed by name."""
    g.conn.execute(
        "MERGE (s:Symbol {name: $name}) "
        "SET s.file = $file, s.kind = $kind, "
        "s.start_byte = $start, s.end_byte = $end_byte",
        {
            "name": name,
            "file": file,
            "kind": kind,
            "start": start,
            "end_byte": end,
        },
    )


def add_use(g: Graph, caller: str, callee: str) -> None:
    """Record that caller uses callee (idempotent edge).

    Raises ValueError naming any endpoint that was never upserted: a
    silent no-op MATCH would hide typos (m0.md §4).
    """
    names = list(dict.fromkeys((caller, callee)))
    result = g.conn.execute(
        "MATCH (s:Symbol) WHERE s.name IN $names RETURN s.name",
        {"names": names},
    )
    found = set()
    while result.has_next():
        found.add(result.get_next()[0])
    missing = [n for n in names if n not in found]
    if missing:
        raise ValueError("add_use: unknown symbol(s): " + ", ".join(missing))
    g.conn.execute(
        "MATCH (a:Symbol {name: $caller}), (b:Symbol {name: $callee}) "
        "MERGE (a)-[:USES]->(b)",
        {"caller": caller, "callee": callee},
    )


def impact(g: Graph, name: str, depth: int) -> list[list[str]]:
    """Layered breadth-first users-of-users of `name`, up to `depth` hops.

    Layer i holds symbols i+1 hops away; names are deduplicated across
    layers (a symbol appears only at its shortest hop distance) and sorted
    within each layer for determinism.
    """
    layers: list[list[str]] = []
    visited = {name}
    frontier = [name]
    for _ in range(depth):
        result = g.conn.execute(
            "MATCH (u:Symbol)-[:USES]->(s:Symbol) "
            "WHERE s.name IN $names RETURN DISTINCT u.name",
            {"names": frontier},
        )
        users = set()
        while result.has_next():
            users.add(result.get_next()[0])
        fresh = sorted(users - visited)
        if not fresh:
            break
        layers.append(fresh)
        visited.update(fresh)
        frontier = fresh
    return layers
