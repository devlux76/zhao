"""Shared TS fixture helpers for the M3.5 pack regression tests (bugs
ae74488 / fb814aa).

Hermetic: each call writes a repo under pytest's tmp_path and opens ONE Ladybug
store, exactly like tests/m1/test_ts_resolve.py. No network, no services. The
observation helpers read the graph through public-ish graph queries (the same
shape the M1 TS suite uses), never the resolver internals.
"""

from pathlib import Path

from glyphon.graph import _rows, init_schema, open_graph
from glyphon.indexer import index_repo


def write_repo(tmp_path, name: str, sources: dict) -> Path:
    root = Path(tmp_path) / name
    for rel, data in sources.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


def index(tmp_path, name: str, sources: dict):
    """Build + cold-index a hermetic TS repo; return its single graph handle."""
    root = write_repo(tmp_path, name, sources)
    g = open_graph(Path(tmp_path) / f"{name}-store")
    init_schema(g)
    index_repo(root, g)
    return g


def resolved(g) -> set[tuple]:
    """(file, target_name, in_symbol, target_file, target_name_path) per USES."""
    return {
        tuple(r)
        for r in _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(e:Symbol) "
            "RETURN r.file, r.target_name, e.name_path, s.file, s.name_path",
        )
    }


def unresolved(g) -> set[tuple]:
    """(file, target_name, in_symbol) for every ref with resolved=false."""
    return {
        tuple(r)
        for r in _rows(
            g,
            "MATCH (r:Ref) WHERE r.resolved = false "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(e:Symbol) "
            "RETURN r.file, r.target_name, e.name_path",
        )
    }


def symbol_paths(g) -> set[str]:
    """Every stored symbol name_path (symbol-level recall observation)."""
    return {r[0] for r in _rows(g, "MATCH (s:Symbol) RETURN s.name_path")}
