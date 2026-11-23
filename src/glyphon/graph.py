"""Ladybug schema v1 + store operations (m1.md §3.3, storage.md §3).

Ladybug 0.22.3 quirks (probed): the database path is a FILE (not a directory
as in Kuzu); ``end`` is a reserved column name and ``$end`` a rejected
parameter name (hence end_byte/$end_byte); FTS lives in an extension that
must be LOADed per database open (init_schema handles INSTALL-on-demand).

Source bytes for sig_hash and rule-0 resolution are recovered through the
packs' content-addressed parse cache, keyed by the sha256 this module already
receives/stores (see packs/__init__.py); a hash-verified disk read via
``Graph.root`` is the fallback. If neither is available, sig_hash degrades to
"" and resolve_ref conservatively returns None (precision first).
"""

import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import ladybug

from glyphon.packs import (
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    cached_source,
)

_ID_MASK = 0x7FFF_FFFF_FFFF_FFFF


@dataclass
class Graph:
    db: ladybug.Database
    conn: ladybug.Connection
    root: Path | None = None  # repo root; set by indexer/activate_repo


def open_graph(path: Path) -> Graph:
    """Open (or create) an embedded Ladybug database; creates the parent dir."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = ladybug.Database(path)
    return Graph(db=db, conn=ladybug.Connection(db))


def _rows(g: Graph, query: str, params: dict | None = None) -> list[list]:
    result = g.conn.execute(query, params or {})
    out = []
    while result.has_next():
        out.append(result.get_next())
    return out


_SCHEMA = (
    "CREATE NODE TABLE IF NOT EXISTS File("
    "path STRING, lang STRING, sha256 STRING, mtime_ns INT64, "
    "indexed_at INT64, PRIMARY KEY(path))",
    "CREATE NODE TABLE IF NOT EXISTS Symbol("
    "id INT64, file STRING, name_path STRING, kind STRING, "
    "start_byte INT64, end_byte INT64, body_start INT64, body_end INT64, "
    "sig_hash STRING, PRIMARY KEY(id))",
    "CREATE NODE TABLE IF NOT EXISTS Ref("
    "id INT64, file STRING, target_name STRING, kind STRING, "
    "start_byte INT64, end_byte INT64, resolved BOOL, PRIMARY KEY(id))",
    "CREATE REL TABLE IF NOT EXISTS DEFINES(FROM File TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS USES(FROM Ref TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS IN_SYMBOL(FROM Ref TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS IMPORTS(FROM File TO File)",
)


def init_schema(g: Graph) -> None:
    """Create schema v1 + the Symbol.name_path FTS index; idempotent."""
    for stmt in _SCHEMA:
        g.conn.execute(stmt)
    # FTS extension: LOAD first (no network when already installed); INSTALL
    # only as a fallback. Required per database open (probed on 0.22.3).
    try:
        g.conn.execute("LOAD EXTENSION FTS")
    except Exception:
        g.conn.execute("INSTALL FTS")
        g.conn.execute("LOAD EXTENSION FTS")
    try:
        g.conn.execute("CALL CREATE_FTS_INDEX('Symbol', 'symbol_fts', ['name_path'])")
    except Exception as exc:
        if "already exists" not in str(exc):
            raise


def symbol_id(file: str, s: ExtractedSymbol) -> int:
    """Deterministic id (m1.md §3.3): sha256(file:name_path:start_byte)[:8]."""
    digest = hashlib.sha256(f"{file}:{s.name_path}:{s.start_byte}".encode()).digest()
    return int.from_bytes(digest[:8]) & _ID_MASK


def ref_id(file: str, r: ExtractedRef) -> int:
    digest = hashlib.sha256(f"{file}:{r.target_name}:{r.start_byte}".encode()).digest()
    return int.from_bytes(digest[:8]) & _ID_MASK


def _source_for(g: Graph, file: str, digest: str) -> bytes | None:
    source = cached_source(digest)
    if source is not None:
        return source
    if g.root is not None:
        p = g.root / file
        if p.is_file():
            data = p.read_bytes()
            if hashlib.sha256(data).hexdigest() == digest:
                return data
    return None


def replace_file(
    g: Graph,
    path: str,
    lang: str,
    sha256: str,
    mtime_ns: int,
    symbols: list[ExtractedSymbol],
    refs: list[ExtractedRef],
    imports: list[ExtractedImport],
    resolve: Callable[[str, ExtractedRef], int | None],
) -> None:
    """Replace everything stored for one file in ONE transaction (m1.md §3.3).

    Deletes old symbols/refs/edges, inserts new with deterministic ids,
    MERGEd File node, DEFINES, per-ref resolution (USES), IN_SYMBOL, and
    IMPORTS edges for repo-resolvable modules.
    """
    source = _source_for(g, path, sha256)
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        # Refs elsewhere whose USES targets are about to be detached must
        # lose their resolved flag (no flag without an edge, m1.md §3.3).
        conn.execute(
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.file = $f AND r.file <> $f "
            "SET r.resolved = false",
            {"f": path},
        )
        conn.execute("MATCH (s:Symbol {file: $f}) DETACH DELETE s", {"f": path})
        conn.execute("MATCH (r:Ref {file: $f}) DETACH DELETE r", {"f": path})
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        conn.execute(
            "MERGE (f:File {path: $p}) "
            "SET f.lang = $lang, f.sha256 = $sha, f.mtime_ns = $mt, f.indexed_at = $iat",
            {"p": path, "lang": lang, "sha": sha256, "mt": mtime_ns, "iat": time.time_ns()},
        )
        for s in symbols:
            sid = symbol_id(path, s)
            sig_hash = (
                hashlib.sha256(source[s.start_byte : s.body_start]).hexdigest()
                if source is not None
                else ""
            )
            conn.execute(
                "CREATE (s:Symbol {id: $id, file: $f, name_path: $np, kind: $kind, "
                "start_byte: $sb, end_byte: $eb, body_start: $bs, body_end: $be, "
                "sig_hash: $sig})",
                {
                    "id": sid,
                    "f": path,
                    "np": s.name_path,
                    "kind": s.kind,
                    "sb": s.start_byte,
                    "eb": s.end_byte,
                    "bs": s.body_start,
                    "be": s.body_end,
                    "sig": sig_hash,
                },
            )
            conn.execute(
                "MATCH (f:File {path: $p}), (s:Symbol {id: $id}) "
                "MERGE (f)-[:DEFINES]->(s)",
                {"p": path, "id": sid},
            )
        for r in refs:
            rid = ref_id(path, r)
            conn.execute(
                "CREATE (r:Ref {id: $id, file: $f, target_name: $tn, kind: $kind, "
                "start_byte: $sb, end_byte: $eb, resolved: false})",
                {
                    "id": rid,
                    "f": path,
                    "tn": r.target_name,
                    "kind": r.kind,
                    "sb": r.start_byte,
                    "eb": r.end_byte,
                },
            )
            if r.in_symbol is not None:
                for s in symbols:
                    if (
                        s.name_path == r.in_symbol
                        and s.start_byte <= r.start_byte
                        and r.end_byte <= s.end_byte
                    ):
                        conn.execute(
                            "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) "
                            "MERGE (r)-[:IN_SYMBOL]->(s)",
                            {"rid": rid, "sid": symbol_id(path, s)},
                        )
            target = resolve(path, r)
            if target is not None:
                conn.execute(
                    "MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": rid}
                )
                conn.execute(
                    "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) "
                    "MERGE (r)-[:USES]->(s)",
                    {"rid": rid, "sid": target},
                )
        _resolve._imports_edges(g, path, imports)
        conn.execute("COMMIT")
    except Exception:
        # Ladybug auto-aborts on statement failure; a bare ROLLBACK then
        # raises "No active transaction" and would mask the root error.
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def remove_file(g: Graph, path: str) -> None:
    """Remove the file node plus its symbols, refs and edges (one txn).

    DETACH DELETE: plain DELETE fails when another file holds an incoming
    IMPORTS edge (m1.md §3.3). Refs in OTHER files that USES-ed the removed
    symbols are reset to resolved=false before their edges disappear.
    """
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        conn.execute(
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.file = $f AND r.file <> $f "
            "SET r.resolved = false",
            {"f": path},
        )
        conn.execute("MATCH (s:Symbol {file: $f}) DETACH DELETE s", {"f": path})
        conn.execute("MATCH (r:Ref {file: $f}) DETACH DELETE r", {"f": path})
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        conn.execute("MATCH (f:File {path: $p}) DETACH DELETE f", {"p": path})
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def set_resolved(g: Graph, ref_id: int, symbol_id: int | None) -> None:
    """Toggle a ref's resolved flag and USES edge (no silent no-ops)."""
    if symbol_id is None:
        g.conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = false", {"rid": ref_id})
        g.conn.execute("MATCH (r:Ref {id: $rid})-[e:USES]->() DELETE e", {"rid": ref_id})
        return
    if not _rows(g, "MATCH (s:Symbol {id: $sid}) RETURN s.id", {"sid": symbol_id}):
        raise ValueError(f"set_resolved: unknown symbol id {symbol_id}")
    g.conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": ref_id})
    g.conn.execute(
        "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) MERGE (r)-[:USES]->(s)",
        {"rid": ref_id, "sid": symbol_id},
    )


def refresh_resolution(
    g: Graph,
    path: str,
    imports: list[ExtractedImport],
    resolve: Callable[[str, ExtractedRef], int | None],
) -> None:
    """Deferred cross-file pass (storage.md §5) over a file's STORED refs.

    The indexer walks files in sorted order, so a from-import target may not
    be indexed yet when replace_file first runs resolution. After all files
    are stored, this re-runs resolution and refreshes IMPORTS edges for each
    written file. One transaction; idempotent.
    """
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        ref_rows = _rows(
            g,
            "MATCH (r:Ref) WHERE r.file = $f "
            "RETURN r.id, r.target_name, r.kind, r.start_byte, r.end_byte",
            {"f": path},
        )
        enclosing: dict[int, str] = {}
        for rid, np in _rows(
            g,
            "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) WHERE r.file = $f "
            "RETURN r.id, s.name_path",
            {"f": path},
        ):
            enclosing[rid] = np
        for rid, tn, kind, sb, eb in ref_rows:
            ref = ExtractedRef(tn, kind, sb, eb, enclosing.get(rid))
            set_resolved(g, rid, resolve(path, ref))
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        _resolve._imports_edges(g, path, imports)
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


# --- resolution machinery re-exports (moved to glyphon.resolve) --------------
# graph.py outgrew the 500-line hook limit; the resolution machinery now lives
# in glyphon.resolve, but tests/eval import these names from glyphon.graph.
# Only the module object is imported here and attributes resolve lazily
# (PEP 562), so the graph <-> resolve cycle is safe in either import order.
from glyphon import resolve as _resolve  # noqa: E402

_RESOLVE_EXPORTS = frozenset(
    {
        "_module_to_file",
        "_ts_module_to_file",
        "_module_mapper",
        "_imports_edges",
        "_ANALYSIS_CACHE_MAX",
        "_ANALYSIS_CACHE",
        "_analysis_for",
        "resolve_ref",
        "_visible_imports",
    }
)


def __getattr__(name: str):
    if name in _RESOLVE_EXPORTS:
        return getattr(_resolve, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")