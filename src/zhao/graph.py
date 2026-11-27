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

from zhao.packs import (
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
    # id(bindings) -> (bindings, module_sites, by_scope): per-analysis
    # visible-import grouping for _resolve_core (db6a7da). Strong-refs the
    # bindings key, so ids cannot be recycled while an entry lives.
    _vcache: dict | None = None
    # Bumped by every writer that can change the File PATH set (replace_file,
    # remove_file, bulk load, init_schema migration). resolve_ref's module-
    # mapping memo (below) is only valid within one generation (db6a7da).
    _files_gen: int = 0
    _map_memo: dict | None = None
    _map_memo_gen: int = -1
    # path -> (lang, sha256) from ONE File scan (db6a7da); maintained by the
    # same three File writers as _file_cache (replace_file inside the txn,
    # remove_file pop, bulk rebuild). resolve_ref's per-File probe reads this
    # instead of hitting Ladybug once per ref.
    _meta_cache: dict | None = None
    # path -> [(symbol_id, name_path)] from ONE DEFINES scan (db6a7da);
    # maintained by the same symbol writers. resolve_ref's rule-1 candidate
    # scan and the import/re-export hop's plain_ids probe read this.
    _defs_cache: dict | None = None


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
    """Create schema v1 and the Symbol.name_path FTS index. Migrate old stores."""
    for stmt in _SCHEMA:
        g.conn.execute(stmt)
    try:
        g.conn.execute("ALTER TABLE File ADD size INT64")
    except Exception as exc:
        if "already has property" not in str(exc):
            raise
    # Invalidate pre-7730be8 Elixir ranges that escaped their defining block.
    g.conn.execute(
        "MATCH (f:File)-[:DEFINES]->(m:Symbol), (f)-[:DEFINES]->(s:Symbol) "
        "WHERE f.lang = 'elixir' AND f.sha256 <> '' AND m.kind = 'module' "
        "AND s.name_path STARTS WITH (m.name_path + '/') AND m.start_byte < s.start_byte "
        "AND s.start_byte < m.end_byte AND m.end_byte < s.end_byte SET f.sha256 = ''"
    )
    g._file_cache = None
    g._meta_cache = None
    g._files_gen += 1  # invalidate the map memo across store opens/migrations
    # Load FTS per database open. Install only when it is missing.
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
    conn = g.conn
    try:
        # Evictions sit inside the guard too: an interrupt between them and
        # BEGIN must still reach reset_warm_maps (Codex r4).
        invalidate_symbol_cache(g)
        if g._file_cache is not None:
            g._file_cache.pop(path, None)
        if g._ref_cache is not None:
            g._ref_cache.pop(path, None)
        if g._meta_cache is not None:
            g._meta_cache.pop(path, None)
        if g._defs_cache is not None:
            g._defs_cache.pop(path, None)
        # BEGIN sits inside the guard (round 2): a failed BEGIN must reach the
        # reset below, or the pre-txn pops above leave dep.py missing from the
        # warm maps while the store still holds it.
        conn.execute("BEGIN TRANSACTION")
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
        # db6a7da: File/Symbol cache entries for this path are seeded INSIDE
        # the txn (resolve_ref's own-file probes must see this File node and
        # its symbols, exactly like the pre-cache graph queries did), and
        # popped again if the txn fails (conservative: the next run reindexes).
        def _cache_seed() -> None:
            if g._file_cache is not None:
                g._file_cache[path] = (sha256, mtime_ns, size)
            if g._meta_cache is not None:
                g._meta_cache[path] = (lang, sha256)
            if g._defs_cache is not None:
                g._defs_cache[path] = list(zip(sids, [s.name_path for s in symbols]))
            g._files_gen += 1  # File-set writers invalidate the map memo

        _cache_seed()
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
        # (file/meta/defs were already seeded inside the txn; the file_cache
        # line below only re-asserts the same entry.)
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
    except BaseException:  # incl. KeyboardInterrupt at BEGIN: warm maps must not outlive it
        # Ladybug auto-aborts on statement failure; a bare ROLLBACK then
        # raises "No active transaction" and would mask the root error.
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        # The txn never landed: the inside-txn seeds must not survive, and
        # the other paths' entries must match the rolled-back store (b30e826).
        reset_warm_maps(g)
        raise


def remove_file(g: Graph, path: str) -> None:
    """Remove the file node plus its symbols, refs and edges (one txn).

    DETACH DELETE: plain DELETE fails when another file holds an incoming
    IMPORTS edge (m1.md §3.3). Refs in OTHER files that USES-ed the removed
    symbols are reset to resolved=false before their edges disappear.
    m1.4: reset + symbol delete use DEFINES/USES traversal (no property
    scans); the file delete statement itself is unchanged.
    """
    g._files_gen += 1  # File-set writers invalidate the map memo (db6a7da)
    conn = g.conn
    try:  # evictions inside the guard, see replace_file
        invalidate_symbol_cache(g)
        if g._file_cache is not None:
            g._file_cache.pop(path, None)
        if g._ref_cache is not None:
            g._ref_cache.pop(path, None)
        if g._meta_cache is not None:
            g._meta_cache.pop(path, None)
        if g._defs_cache is not None:
            g._defs_cache.pop(path, None)
        conn.execute("BEGIN TRANSACTION")  # inside the guard (round 2), see replace_file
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
    except BaseException:  # incl. KeyboardInterrupt at BEGIN, see replace_file
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        # The pre-txn pops above assumed the delete would land; after a
        # rollback the file is still stored, so rebuild every warm map.
        reset_warm_maps(g)
        raise


# --- resolution machinery re-exports (moved to zhao.resolve) --------------
# graph.py outgrew the 500-line hook limit; the resolution machinery now lives
# in zhao.resolve, but tests/eval import these names from zhao.graph.
# Only the module object is imported here and attributes resolve lazily
# (PEP 562), so the graph <-> resolve cycle is safe in either import order.
from zhao import resolve as _resolve  # noqa: E402
from zhao.caches import (  # noqa: E402,F401  (m1.4 §2.2-§2.4, db6a7da)
    defs_map,
    file_map,
    file_meta_map,
    invalidate_symbol_cache,
    name_path_map,
    reset_warm_maps,
)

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
        "refresh_resolution",
        "set_resolved",
    }
)


def __getattr__(name: str):
    if name in _RESOLVE_EXPORTS:
        return getattr(_resolve, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
