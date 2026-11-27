"""Cached single-scan lookup maps over the Ladybug store (m1.4 §2.2-§2.4, db6a7da).

Moved out of graph.py (500-line hook limit) next to the same precedent as
zhao.resolve/zhao.resolve_modules: these are the lazily-built, writer-maintained
read maps the navigate/write hot paths consult instead of re-scanning the
graph per call. Every entry is invalidated or updated by the ONLY writers of
the underlying rows: ``graph.replace_file``, ``graph.remove_file``, the bulk
COPY load, and ``graph.init_schema`` (which clears stale File hashes).

``graph`` re-exports all five names at module bottom, so ``from zhao.graph
import file_map`` keeps working; ``graph`` is imported lazily inside
``_rows`` at CALL time, so either module can be imported first.
"""


def _rows(*args, **kwargs):
    # Lazy: graph re-exports this module's names at import, so a top-level
    # `from zhao import graph` made `import zhao.caches` fail in a fresh process.
    from zhao import graph

    return graph._rows(*args, **kwargs)


def invalidate_symbol_cache(g) -> None:
    """Drop the impact name_path map (m1.4 §2.4). Called by EVERY symbol
    write (replace_file, remove_file, bulk load) BEFORE the write, so even a
    failed/rolled-back write only costs a rebuild, never a stale read."""
    g._np_cache = None


def reset_warm_maps(g) -> None:
    """Drop EVERY warm map after a failed/rolled-back write (db6a7da fix).

    A failed write pops only the touched path's entries, but a map that is
    not None is never rebuilt, so the popped path would read as absent while
    the store still holds it (the rollback restored it). Setting the maps to
    None forces one clean rebuild from the committed store on next use."""
    g._np_cache = None
    g._file_cache = None
    g._ref_cache = None
    g._meta_cache = None
    g._defs_cache = None
    g._files_gen += 1  # the File set may differ from the one the memo saw


def name_path_map(g) -> dict[str, list[int]]:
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


def file_map(g) -> dict[str, tuple]:
    """path -> (sha256, mtime_ns, size) from ONE File scan, cached (m1.4
    §2.3). replace_file updates its entry after commit, remove_file drops
    it, bulk rebuilds it — those are the only File writers, so the cache
    cannot go stale. size None/-1 = unknown (pre-M1.4 record)."""
    if g._file_cache is None:
        g._file_cache = {
            r[0]: (r[1], r[2], r[3])
            for r in _rows(
                g, "MATCH (f:File) RETURN f.path, f.sha256, f.mtime_ns, f.size"
            )
        }
    return g._file_cache


def file_meta_map(g) -> dict[str, tuple]:
    """path -> (lang, sha256) from ONE File scan, cached (db6a7da). Maintained
    entry-wise by replace_file (set inside the txn so resolve_ref sees its own
    File node, popped on rollback) and remove_file (pop); bulk seeds it. This
    is the File-set + language source for resolution — the same rows the
    former per-ref ``MATCH (f:File {path}) RETURN f.lang, f.sha256`` probe
    read."""
    if g._meta_cache is None:
        g._meta_cache = {
            r[0]: (r[1], r[2])
            for r in _rows(g, "MATCH (f:File) RETURN f.path, f.lang, f.sha256")
        }
    return g._meta_cache


def defs_map(g) -> dict[str, list]:
    """path -> [(symbol_id, name_path)] from ONE DEFINES scan, cached
    (db6a7da). Same writers maintain it as file_meta_map. Membership-equal to
    the former per-ref ``MATCH (f:File {path})-[:DEFINES]->(s) RETURN s.id,
    s.name_path`` probe (row ORDER may differ: _resolve_core only counts
    candidates / unions into sets, so it is order-independent by design)."""
    if g._defs_cache is None:
        m: dict[str, list] = {}
        for f, sid, np in _rows(
            g,
            "MATCH (f:File)-[:DEFINES]->(s:Symbol) "
            "RETURN f.path, s.id, s.name_path",
        ):
            m.setdefault(f, []).append((sid, np))
        g._defs_cache = m
    return g._defs_cache
