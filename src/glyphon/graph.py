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
    # name_path -> [symbol ids] map for impact (m1.4 §2.2/§2.4); built lazily
    # from ONE scan, invalidated by every symbol write (replace_file /
    # remove_file / bulk load). None = not built / stale.
    _np_cache: dict | None = None
    # path -> (sha256, mtime_ns, size) skip-check map (m1.4 §2.3); lazy from
    # one File scan, kept current by replace_file/remove_file/bulk. None =
    # not built. Every File write goes through those three functions.
    _file_cache: dict | None = None
    # path -> (ref_rows, enclosing) STORED-ref record for refresh passes
    # (m1.4 §2.3); invalidated per file on replace/remove, populated by the
    # indexer's batched reads and by bulk. Ref LISTS change only when their
    # own file is replaced/removed (resolution flags are not cached here).
    _ref_cache: dict | None = None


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
    "path STRING, lang STRING, sha256 STRING, mtime_ns INT64, size INT64, "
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
    """Create schema v1 + the Symbol.name_path FTS index; idempotent.

    Also migrates pre-M1.4 stores: File gains ``size INT64`` (m1.4 §2.3).
    CREATE TABLE IF NOT EXISTS does not add columns to an existing table, so
    an ALTER TABLE ADD is attempted and the "already has property" error is
    swallowed (probed on ladybug 0.22.3). Existing rows read size=None, which
    the indexer treats as unknown (hash path) — never a false skip.
    """
    for stmt in _SCHEMA:
        g.conn.execute(stmt)
    try:
        g.conn.execute("ALTER TABLE File ADD size INT64")
    except Exception as exc:
        if "already has property" not in str(exc):
            raise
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


def invalidate_symbol_cache(g: Graph) -> None:
    """Drop the impact name_path map (m1.4 §2.4). Called by EVERY symbol
    write (replace_file, remove_file, bulk load) BEFORE the write, so even a
    failed/rolled-back write only costs a rebuild, never a stale read."""
    g._np_cache = None


def name_path_map(g: Graph) -> dict[str, list[int]]:
    """name_path -> [symbol ids] from ONE scan, cached until the next symbol
    write (m1.4 §2.2 fallback: ladybug 0.22.3 has no secondary indexes).
    impact's BFS layers look frontiers up here instead of re-scanning 100k
    rows per layer. Insertion order preserves scan order per name_path."""
    if g._np_cache is None:
        m: dict[str, list[int]] = {}
        for np, sid in _rows(g, "MATCH (s:Symbol) RETURN s.name_path, s.id"):
            m.setdefault(np, []).append(sid)
        g._np_cache = m
    return g._np_cache


def file_map(g: Graph) -> dict[str, tuple]:
    """path -> (sha256, mtime_ns, size) from ONE File scan, cached (m1.4
    §2.3). replace_file updates its entry after commit, remove_file drops
    it, bulk rebuilds it — those are the only File writers, so the cache
    cannot go stale. size None/-1 = unknown (pre-M1.4 record)."""
    if g._file_cache is None:
        g._file_cache = {
            r[0]: (r[1], r[2], r[3])
            for r in _rows(g, "MATCH (f:File) RETURN f.path, f.sha256, f.mtime_ns, f.size")
        }
    return g._file_cache


def enclosing_for(symbols, ref) -> str | None:
    """The IN_SYMBOL match replace_file applies: innermost enclosing symbol
    name_path iff some stored symbol has that name_path AND contains the ref
    range. Shared by replace_file's callers, bulk staging and the indexer's
    written-file refresh so all three agree exactly."""
    if ref.in_symbol is None:
        return None
    for s in symbols:
        if (
            s.name_path == ref.in_symbol
            and s.start_byte <= ref.start_byte
            and ref.end_byte <= s.end_byte
        ):
            return ref.in_symbol
    return None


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

    m1.4 write-path optimizations (behavior-identical): the foreign-ref
    reset and symbol delete traverse File-[:DEFINES]->Symbol (and <-USES-)
    instead of scanning Symbol.file / the USES join; node inserts are
    UNWIND-batched, edges per-row CREATE after the detach delete (UNWIND
    MATCH+MERGE degrades on ladybug 0.22.3, probed). File.size is stat'd via
    Graph.root (the pinned signature has no size param); -1 = unknown.
    """
    source = _source_for(g, path, sha256)
    size = -1
    if g.root is not None:
        try:
            size = (g.root / path).stat().st_size
        except OSError:
            size = -1
    invalidate_symbol_cache(g)
    if g._file_cache is not None:
        g._file_cache.pop(path, None)
    if g._ref_cache is not None:
        g._ref_cache.pop(path, None)
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        # Refs elsewhere whose USES targets are about to be detached must
        # lose their resolved flag (no flag without an edge, m1.md §3.3).
        # Traversal form of: MATCH (r:Ref)-[:USES]->(s:Symbol)
        #                    WHERE s.file = $f AND r.file <> $f ...
        conn.execute(
            "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol)<-[:USES]-(r:Ref) "
            "WHERE r.file <> $p SET r.resolved = false",
            {"p": path},
        )
        conn.execute(
            "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) DETACH DELETE s",
            {"p": path},
        )
        conn.execute("MATCH (r:Ref {file: $f}) DETACH DELETE r", {"f": path})
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        conn.execute(
            "MERGE (f:File {path: $p}) "
            "SET f.lang = $lang, f.sha256 = $sha, f.mtime_ns = $mt, f.size = $size, "
            "f.indexed_at = $iat",
            {
                "p": path, "lang": lang, "sha": sha256, "mt": mtime_ns,
                "size": size, "iat": time.time_ns(),
            },
        )
        sids = [symbol_id(path, s) for s in symbols]
        if symbols:
            conn.execute(
                "UNWIND range(1, size($ids)) AS i CREATE (s:Symbol {"
                "id: $ids[i], file: $files[i], name_path: $nps[i], kind: $kinds[i], "
                "start_byte: $sbs[i], end_byte: $ebs[i], body_start: $bss[i], "
                "body_end: $bes[i], sig_hash: $sigs[i]})",
                {
                    "ids": sids,
                    "files": [path] * len(symbols),
                    "nps": [s.name_path for s in symbols],
                    "kinds": [s.kind for s in symbols],
                    "sbs": [s.start_byte for s in symbols],
                    "ebs": [s.end_byte for s in symbols],
                    "bss": [s.body_start for s in symbols],
                    "bes": [s.body_end for s in symbols],
                    "sigs": [
                        hashlib.sha256(source[s.start_byte : s.body_start]).hexdigest()
                        if source is not None
                        else ""
                        for s in symbols
                    ],
                },
            )
            for sid in sids:
                conn.execute(
                    "MATCH (f:File {path: $p}), (s:Symbol {id: $id}) "
                    "CREATE (f)-[:DEFINES]->(s)",
                    {"p": path, "id": sid},
                )
        rids = [ref_id(path, r) for r in refs]
        if refs:
            conn.execute(
                "UNWIND range(1, size($ids)) AS i CREATE (r:Ref {"
                "id: $ids[i], file: $files[i], target_name: $tns[i], kind: $kinds[i], "
                "start_byte: $sbs[i], end_byte: $ebs[i], resolved: false})",
                {
                    "ids": rids,
                    "files": [path] * len(refs),
                    "tns": [r.target_name for r in refs],
                    "kinds": [r.kind for r in refs],
                    "sbs": [r.start_byte for r in refs],
                    "ebs": [r.end_byte for r in refs],
                },
            )
        # All old edges of this file's symbols/refs were DETACH DELETEd above,
        # so edge CREATE == MERGE here (m1.4: CREATE is ~1.5-2x cheaper,
        # probed); IN_SYMBOL pairs are deduped exactly as MERGE would.
        insym_pairs: set[tuple[int, int]] = set()
        for r, rid in zip(refs, rids):
            if r.in_symbol is not None:
                for s, sid in zip(symbols, sids):
                    if (
                        s.name_path == r.in_symbol
                        and s.start_byte <= r.start_byte
                        and r.end_byte <= s.end_byte
                    ):
                        insym_pairs.add((rid, sid))
            target = resolve(path, r)
            if target is not None:
                conn.execute(
                    "MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": rid}
                )
                conn.execute(
                    "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) "
                    "CREATE (r)-[:USES]->(s)",
                    {"rid": rid, "sid": target},
                )
        for rid, sid in sorted(insym_pairs):
            conn.execute(
                "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) "
                "CREATE (r)-[:IN_SYMBOL]->(s)",
                {"rid": rid, "sid": sid},
            )
        _resolve._imports_edges(g, path, imports)
        conn.execute("COMMIT")
        # Keep the write-invalidated caches current (m1.4 §2.3). On failure
        # the entries stay popped ⇒ conservative rebuild, never stale reads.
        if g._file_cache is not None:
            g._file_cache[path] = (sha256, mtime_ns, size)
        if g._ref_cache is not None:
            g._ref_cache[path] = (
                [
                    [rid, r.target_name, r.kind, r.start_byte, r.end_byte]
                    for r, rid in zip(refs, rids)
                ],
                {
                    rid: enc
                    for r, rid in zip(refs, rids)
                    if (enc := enclosing_for(symbols, r)) is not None
                },
            )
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
    m1.4: reset + symbol delete use DEFINES/USES traversal (no property
    scans); the file delete statement itself is unchanged.
    """
    invalidate_symbol_cache(g)
    if g._file_cache is not None:
        g._file_cache.pop(path, None)
    if g._ref_cache is not None:
        g._ref_cache.pop(path, None)
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        conn.execute(
            "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol)<-[:USES]-(r:Ref) "
            "WHERE r.file <> $p SET r.resolved = false",
            {"p": path},
        )
        conn.execute(
            "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) DETACH DELETE s",
            {"p": path},
        )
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
    *,
    ref_rows: list | None = None,
    enclosing: dict | None = None,
    current: dict | None = None,
) -> int:
    """Deferred cross-file pass (storage.md §5) over a file's STORED refs.

    The indexer walks files in sorted order, so a from-import target may not
    be indexed yet when replace_file first runs resolution. After all files
    are stored, this re-runs resolution and refreshes IMPORTS edges for each
    written file. One transaction; idempotent. Returns the unresolved count.

    m1.4 §2.3: callers that already hold the file's exact stored ref rows
    (the indexer just wrote them, or batch-read them for several affected
    files in one scan) may pass ref_rows=[(id, target_name, kind, sb, eb)]
    and enclosing={ref_id: name_path} to skip the per-file Ref/IN_SYMBOL
    scans. When omitted, the rows are read from the graph as before.
    ``current`` maps ref_id -> the USES target the file's last write left
    (None = unresolved); refs whose re-resolved answer already matches are
    not rewritten (diff-only writes — the final state is identical).
    """
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        if ref_rows is None:
            ref_rows = _rows(
                g,
                "MATCH (r:Ref) WHERE r.file = $f "
                "RETURN r.id, r.target_name, r.kind, r.start_byte, r.end_byte",
                {"f": path},
            )
        if enclosing is None:
            enclosing = {}
            for rid, np in _rows(
                g,
                "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) WHERE r.file = $f "
                "RETURN r.id, s.name_path",
                {"f": path},
            ):
                enclosing[rid] = np
        unresolved = 0
        for rid, tn, kind, sb, eb in ref_rows:
            ref = ExtractedRef(tn, kind, sb, eb, enclosing.get(rid))
            target = resolve(path, ref)
            if target is None:
                unresolved += 1
            if current is not None and current.get(rid) == target:
                continue
            set_resolved(g, rid, target)
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        _resolve._imports_edges(g, path, imports)
        conn.execute("COMMIT")
        return unresolved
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