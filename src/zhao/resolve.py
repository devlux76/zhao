"""Resolution machinery for the Ladybug store (m1.md §3.5, m1.2.md §5).

Split out of graph.py (500-line hook limit); graph.py re-exports every name
defined here, so ``from zhao.graph import resolve_ref`` keeps working.
``graph`` is imported as a module and its attributes are accessed at CALL
time, keeping the graph <-> resolve import cycle safe in either order.

Language-pack abstraction (language-abstraction.md §2): this module is the
language-NEUTRAL core. The shared local-rule engine (_resolve_core: rules
0a/0b/0c/1/2) and the exactly-one-present / first-present selection algorithms
live here and in zhao.resolve_modules; the language-specific behavior
(analysis dispatch, module-candidate GENERATION, the import/re-export target
hop) is dispatched through the LanguagePack contract (pack.analyze /
pack.map_module / pack.target_ids), so NO ``lang`` string branch remains here.
Unsupported language ⇒ no pack ⇒ resolution None (unchanged).

The module->file selection layer lives in zhao.resolve_modules and the
digest-keyed binding analysis in zhao.resolve_analysis (500-line hook
headroom); every moved name is re-exported below so ``zhao.resolve``'s
attribute surface is unchanged.
"""

from zhao import graph
from zhao.packs import (
    EXTERNAL_REF_KIND,
    ExtractedImport,
    ExtractedRef,
    RESOLVABLE_REF_KINDS,
)
from zhao.resolve_analysis import (
    _ANALYSIS_CACHE,
    _ANALYSIS_CACHE_MAX,
    _analysis_for,
    analysis_key,
)
from zhao.resolve_modules import (
    _exactly_one,
    _graph_exists,
    _imports_edges,
    _imports_mapped_fn,
    _map_python_module,
    _map_ts_module,
    _module_candidates,
    _module_mapper,
    _module_to_file,
    _package_init,
    _pack_for_lang,
    _reexport_ids,
    _ts_module_candidates,
    _ts_module_to_file,
)
from zhao.resolve_ts import ts_target_ids


def _resolve_core(
    ref: ExtractedRef, analysis, syms, mapper, target_ids, vcache: dict | None = None
) -> int | None:
    """Pure resolution rule engine (m1.md §3.5, m1.2.md §5b) — ONE implementation
    shared by the graph-backed resolve_ref and the bulk path's MapResolver
    (m1.4 §2.1), so the two paths cannot drift apart. Language-neutral: the
    pack-specific mapper / target hop arrive as callbacks.

    ref: a resolvable-family ref ("call" or "external_call") with a non-empty
    dot-free target_name (callers pre-check). external_call targets are
    attempted normally (a repo that defines the module resolves — bug 5f38e6d
    keeps zero-FP); callers treat "unresolved external" as a separate bucket.
    analysis: the ref's file's Analysis (bindings + import_sites).
    syms: [(symbol_id, name_path)] of the ref's OWN file.
    mapper: module -> repo file path | None (the pack's selected present candidate).
    target_ids: (file, name_path) -> iterable of symbol ids (the pack's
        import/re-export hop; may follow ONE hop, see the pack impl).
    vcache: optional dict enabling the per-bindings visible-import grouping
        (db6a7da); identical results, see _visible_imports.
    """
    t = ref.target_name
    bindings, import_sites = analysis.bindings, analysis.import_sites
    # m1.2.md §5b.3: rule-1 conflict and rule-2 lookup see only imports
    # VISIBLE in the ref's scope chain (module-level + enclosing functions).
    imports = _visible_imports(bindings, import_sites, ref, vcache)
    # Rule 0a: any enclosing function scope binds t -> scope-uncertain. A
    # function-local wildcard import binds unknown names (m1.2.md §5b.1).
    for scope in bindings.functions:
        if scope.start_byte <= ref.start_byte < scope.end_byte:
            if t in scope.names or scope.has_star:
                return None
    # Rule 0b: class-body shadow — a ref directly in a class body whose
    # innermost enclosing symbol IS that class (m1.md §3.5). Class scope
    # does not leak into methods (in_symbol would be "C/m", not "C").
    if ref.in_symbol is not None:
        for cs in bindings.classes:
            if (
                cs.start_byte <= ref.start_byte < cs.end_byte
                and ref.in_symbol == cs.name_path
                and t in cs.names
            ):
                return None
    # Rule 0c: module-level rebinding uncertainty (imports are NOT bindings).
    if bindings.module_other.get(t, 0) > 0 or bindings.module_defs.get(t, 0) > 1:
        return None
    # Rule 1: same-file, scope-aware. A candidate's scope path (name_path
    # minus last segment) must be a segment-prefix of the ref's enclosing
    # scope path (both module-level = empty prefix). A method C/helper must
    # not preempt a module-level call's from-import resolution.
    ref_scope = ref.in_symbol.rsplit("/", 1)[0] if ref.in_symbol and "/" in ref.in_symbol else ""
    ref_segs = ref_scope.split("/") if ref_scope else []
    eligible: list[int] = []
    for sid, np in syms:
        if np != t and np.rsplit("/", 1)[-1] != t:
            continue
        cand_scope = np.rsplit("/", 1)[0] if "/" in np else ""
        cand_segs = cand_scope.split("/") if cand_scope else []
        if len(cand_segs) <= len(ref_segs) and ref_segs[: len(cand_segs)] == cand_segs:
            eligible.append(sid)
    if len(eligible) == 1:
        # A visible from-import binding t rebinds the name: def + import (or
        # try/except ImportError fallbacks) are ambiguous -> unresolved. A
        # wildcard import (names ["*"]) rebinds ANY name (m1.2.md §5b.1).
        if any(t in imp.names or "*" in imp.names for imp in imports):
            return None
        return eligible[0]
    if len(eligible) > 1:
        return None
    # Rule 2: from-imports map BOUND names -> ORIGINAL source_names; look
    # the original name up in the module's repo file; unique symbol wins.
    found: set[int] = set()
    for imp in imports:
        if t not in imp.names:
            continue
        idx = imp.names.index(t)
        source_name = imp.source_names[idx] if idx < len(imp.source_names) else t
        target = mapper(imp.module)
        if target is None:
            continue
        found.update(target_ids(target, source_name))
    return next(iter(found)) if len(found) == 1 else None


def resolve_ref(g: graph.Graph, file: str, ref: ExtractedRef) -> int | None:
    """Conservative resolution per m1.md §3.5; symbol id or None.

    Rule 0 (local-binding shadow) needs the file's AST: source bytes are
    recovered via the parse cache keyed by the stored File.sha256 (disk
    fallback, hash-verified). Without source the answer is conservatively
    None — precision first, zero false positives. The binding/import
    analysis itself is cached per (lang, suffix, digest) so a file with N refs is
    parsed once, not N times (m1.3.md §2).

    Symbol lookups traverse File-[:DEFINES]->Symbol instead of scanning
    Symbol.file (m1.4 §2.2: ladybug 0.22.3 has no secondary indexes — probed
    "HASH indexes are currently supported only on node primary keys"). Every
    stored Symbol has exactly one DEFINES edge from its File (maintained by
    replace_file/remove_file/bulk load), so the traversal returns the exact
    same candidate set as the former property scan, ~100× cheaper at 10k.

    Language-specific behavior is dispatched through the pack contract
    (language-abstraction.md §2): pack.map_module selects the module->file
    candidate, pack.target_ids follows the import/re-export hop. No ``lang``
    string branch; unsupported language ⇒ no pack ⇒ None.
    """
    if ref.kind not in RESOLVABLE_REF_KINDS:
        return None
    t = ref.target_name
    if not t or "." in t:
        return None
    # db6a7da: the File-meta and own-symbol lookups come from the cached
    # single-scan maps (maintained by replace_file/remove_file/bulk, seeded
    # inside the txn by replace_file) — the same rows the former per-ref
    # probes read, at dict cost. A missing File row means no metadata.
    meta = graph.file_meta_map(g).get(file)
    if meta is None:
        return None
    lang, digest = meta
    pack = _pack_for_lang(lang)
    if pack is None:
        return None  # unsupported language: unresolved (unchanged)
    analysis = _analysis_for(g, file, lang, digest)
    if analysis is None:
        return None
    syms = graph.defs_map(g).get(file, [])
    exists = _graph_exists(g)
    # db6a7da: every pack's map_module is pure over (file, module, the File
    # set), and the File set only changes through replace_file/remove_file/
    # bulk/init_schema, which bump g._files_gen. The per-generation memo
    # therefore returns exactly what the uncached probe would, while the
    # Elixir candidate scans (module_candidates x ~9 exists probes per ref)
    # collapse to one evaluation per (file, module).
    if g._files_gen != g._map_memo_gen:
        g._map_memo_gen = g._files_gen
        g._map_memo = {}
    memo = g._map_memo

    def mapped_for(f: str, module: str) -> str | None:
        key = (f, pack.language_id)
        sub = memo.get(key)
        if sub is None:
            sub = {}
            memo[key] = sub
        if module in sub:
            return sub[module]
        val = pack.map_module(f, module, exists)
        sub[module] = val
        return val

    def plain_ids(f: str, n: str) -> list[int]:
        return [sid for sid, np in graph.defs_map(g).get(f, []) if np == n]

    def analysis_for(f: str):
        m = graph.file_meta_map(g).get(f)
        # The hop stays within the ref's language: only same-pack files feed it.
        if m is None or m[0] != pack.language_id:
            return None
        return _analysis_for(g, f, m[0], m[1])

    def target_ids(f: str, n: str) -> list[int]:
        return pack.target_ids(
            f, n, plain_ids, analysis_for, lambda m: mapped_for(f, m)
        )

    if g._vcache is None:
        g._vcache = {}
    return _resolve_core(
        ref, analysis, syms, lambda m: mapped_for(file, m), target_ids,
        g._vcache,
    )


class MapResolver:
    """Resolution over in-memory maps for the bulk cold path (m1.4 §2.1).

    Mirrors resolve_ref's graph lookups exactly — same rule engine
    (_resolve_core), same module-candidate order, same pack-selected mapping
    (exactly-one for Python, first-present for TS) — but answers from maps built
    once from the staged extraction instead of per-ref graph queries.
    file_meta: rel -> (lang, sha256); file_symbols: rel -> [(symbol_id,
    name_path)]; analyses: (lang, suffix, sha256) -> Analysis (the pack's uniform
    binding/import/export analysis; m3.md §3.5, language-abstraction.md §2).
    """

    def __init__(self, file_meta: dict, file_symbols: dict, analyses: dict):
        self.file_meta = file_meta
        self.file_symbols = file_symbols
        self.analyses = analyses
        self.file_paths = set(file_meta)
        self._by_name: dict[tuple[str, str], list[int]] = {}
        for f, syms in file_symbols.items():
            for sid, np in syms:
                self._by_name.setdefault((f, np), []).append(sid)
        self._vcache: dict = {}  # per-bindings visible-import grouping (db6a7da)
        # bug 35322e8 (issue #31): file_paths/file_meta are frozen for this
        # resolver's lifetime and every pack's map_module is pure over
        # (file, module, the File set) — the same property the graph path's
        # generation-scoped g._map_memo uses (db6a7da). The cold Elixir run
        # probes ~225k identical (file, module) pairs (rule-2 mapper + IMPORTS
        # staging + the verify re-resolve), recomputing module_candidates —
        # snake/dirname/join — every time. One evaluation per pair instead.
        self._map_memo: dict[tuple[str, str], str | None] = {}

    def map_module(self, file: str, module: str) -> str | None:
        """module -> the pack-selected present file for ``file``'s language
        (m3.md §3.1). Python: exactly-one-candidate (I2 zero-FP). TS:
        first-present (frozen m1.2 behavior). Shared by resolve()'s rule-2
        mapper AND bulk IMPORTS staging so the cold and per-file graphs stay
        shape-identical. Pack-dispatched: no ``lang`` string branch.

        Memoized per (file, module) for the run (bug 35322e8): the answer is a
        pure function of the pair while file_paths stays frozen (bulk_index
        constructs the resolver once from the complete staged extraction).
        Callers that mutate file_meta/file_paths after construction would
        have to clear _map_memo — no in-tree caller does."""
        key = (file, module)
        if key in self._map_memo:
            return self._map_memo[key]
        meta = self.file_meta.get(file)
        if meta is None:
            pack = None
        else:
            pack = _pack_for_lang(meta[0])
        val = (
            None
            if pack is None
            else pack.map_module(file, module, lambda c: c in self.file_paths)
        )
        self._map_memo[key] = val
        return val

    def resolve(self, file: str, ref: ExtractedRef) -> int | None:
        if ref.kind not in RESOLVABLE_REF_KINDS:
            return None
        t = ref.target_name
        if not t or "." in t:
            return None
        meta = self.file_meta.get(file)
        if meta is None:
            return None
        lang, digest = meta
        pack = _pack_for_lang(lang)
        if pack is None:
            return None
        analysis = self.analyses.get(analysis_key(lang, file, digest))
        if analysis is None:
            return None
        syms = self.file_symbols.get(file, [])

        def plain_ids(f: str, n: str) -> list[int]:
            return self._by_name.get((f, n), [])

        def analysis_for(f: str):
            m = self.file_meta.get(f)
            # The hop stays within the ref's language (same-pack guard).
            if m is None or m[0] != pack.language_id:
                return None
            return self.analyses.get(analysis_key(m[0], f, m[1]))

        def target_ids(f: str, n: str) -> list[int]:
            return pack.target_ids(
                f, n, plain_ids, analysis_for, lambda m: self.map_module(f, m)
            )

        return _resolve_core(
            ref, analysis, syms, lambda m: self.map_module(file, m), target_ids,
            self._vcache,
        )


def _visible_imports(
    bindings, import_sites, ref: ExtractedRef, vcache: dict | None = None
) -> list[ExtractedImport]:
    """Imports visible in the ref's scope chain (m1.2.md §5b.3).

    A module-level import (no enclosing function scope) is visible everywhere.
    A function-local import is visible only to refs inside that same function
    scope (or nested within it) — a local import in sibling function g must
    not block or feed resolution of a call in f.

    The per-ref scan costs |sites| x |functions| and dominated the apply/undo
    refresh once the graph probes were removed (db6a7da). With ``vcache``, each
    bindings object is grouped ONCE — module-level sites plus sites bucketed
    by their innermost enclosing function, exactly the classification the
    uncached loop computes — and a ref only scans the buckets. Membership is
    identical; the returned ORDER may differ (module sites first), which is
    inert: both consumers only test ``t in imp.names`` (rule 1) or union into
    a ``found`` SET (rule 2)."""
    if vcache is None:
        visible: list[ExtractedImport] = []
        for sb, _eb, imp in import_sites:
            enc = None
            for sc in bindings.functions:
                if sc.start_byte <= sb < sc.end_byte:
                    if enc is None or sc.start_byte > enc.start_byte:
                        enc = sc  # innermost enclosing function scope
            if enc is None or (enc.start_byte <= ref.start_byte < enc.end_byte):
                visible.append(imp)
        return visible
    key = id(bindings)
    hit = vcache.get(key)
    if hit is None or hit[0] is not bindings:
        module_sites: list[ExtractedImport] = []
        by_scope: dict[object, list] = {}
        for sb, _eb, imp in import_sites:
            enc = None
            for sc in bindings.functions:
                if sc.start_byte <= sb < sc.end_byte:
                    if enc is None or sc.start_byte > enc.start_byte:
                        enc = sc
            if enc is None:
                module_sites.append(imp)
            else:
                by_scope.setdefault(enc, []).append(imp)
        hit = (bindings, module_sites, by_scope)
        if len(vcache) > 512:  # strong refs bound the cache's memory
            vcache.clear()
        vcache[key] = hit
    visible = list(hit[1])
    for sc, sites in hit[2].items():
        if sc.start_byte <= ref.start_byte < sc.end_byte:
            visible.extend(sites)
    return visible


# --- write-pass machinery moved out of zhao.graph (500-line hook, db6a7da) --
# graph.py re-exports both names through _RESOLVE_EXPORTS, so
# ``from zhao.graph import refresh_resolution`` keeps working.

def set_resolved(g, ref_id: int, symbol_id: int | None) -> None:
    """Toggle a ref's resolved flag and USES edge (no silent no-ops)."""
    if symbol_id is None:
        g.conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = false", {"rid": ref_id})
        g.conn.execute("MATCH (r:Ref {id: $rid})-[e:USES]->() DELETE e", {"rid": ref_id})
        return
    if not graph._rows(g, "MATCH (s:Symbol {id: $sid}) RETURN s.id", {"sid": symbol_id}):
        raise ValueError(f"set_resolved: unknown symbol id {symbol_id}")
    g.conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": ref_id})
    g.conn.execute(
        "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) MERGE (r)-[:USES]->(s)",
        {"rid": ref_id, "sid": symbol_id},
    )


def refresh_resolution(
    g,
    path: str,
    imports: list[ExtractedImport],
    resolve,
    *,
    ref_rows: list | None = None,
    enclosing: dict | None = None,
    current: dict | None = None,
) -> int:
    """Deferred cross-file pass (storage.md §5) over a file's STORED refs.

    The indexer walks files in sorted order, so a from-import target may not
    be indexed yet when replace_file first runs resolution. After all files
    are stored, this re-runs resolution and refreshes IMPORTS edges for each
    written file. Idempotent. Returns the unresolved count.

    m1.4 §2.3: callers that already hold the file's exact stored ref rows
    (the indexer just wrote them, or batch-read them for several affected
    files in one scan) may pass ref_rows=[(id, target_name, kind, sb, eb)]
    and enclosing={ref_id: name_path} to skip the per-file Ref/IN_SYMBOL
    scans. When omitted, the rows are read from the graph as before.
    ``current`` maps ref_id -> the USES target the file's last write left
    (None = unresolved); refs whose re-resolved answer already matches are
    not rewritten (diff-only writes — the final state is identical).

    db6a7da: the per-file transaction costs ~20 ms even when NOTHING
    changed (ladybug BEGIN/COMMIT), and the importer refresh touches ~all
    files of a repo per edit — 112 no-op transactions were half the undo
    time. Reads and resolution now happen outside any transaction; a BEGIN
    is opened only when a write actually differs (a flipped ref or a
    changed IMPORTS edge), restoring the same final state as the former
    unconditional DELETE-all + MERGE.
    """
    conn = g.conn
    if ref_rows is None:
        ref_rows = graph._rows(
            g,
            "MATCH (r:Ref) WHERE r.file = $f "
            "RETURN r.id, r.target_name, r.kind, r.start_byte, r.end_byte",
            {"f": path},
        )
    if enclosing is None:
        enclosing = {}
        for rid, np in graph._rows(
            g,
            "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) WHERE r.file = $f "
            "RETURN r.id, s.name_path",
            {"f": path},
        ):
            enclosing[rid] = np
    unresolved = 0
    flips: list[tuple[int, int | None]] = []
    for rid, tn, kind, sb, eb in ref_rows:
        ref = ExtractedRef(tn, kind, sb, eb, enclosing.get(rid))
        target = resolve(path, ref)
        # bug 5f38e6d: an unresolved external (stdlib/dep remote call) is
        # marked external, not a broken call — it never counts here.
        if target is None and kind != EXTERNAL_REF_KIND:
            unresolved += 1
        if current is not None and current.get(rid) == target:
            continue
        flips.append((rid, target))

    # IMPORTS diff: mapper output (in-memory exists) vs stored edges.
    mapped = _imports_mapped_fn(g, path)
    want = {t for t in (mapped(imp.module) for imp in imports) if t is not None}
    have = {
        r[0]
        for r in graph._rows(
            g,
            "MATCH (f:File {path: $p})-[:IMPORTS]->(b:File) RETURN b.path",
            {"p": path},
        )
    }
    add, drop = want - have, have - want
    if not flips and not add and not drop:
        return unresolved

    conn.execute("BEGIN TRANSACTION")
    try:
        for rid, target in flips:
            set_resolved(g, rid, target)
        for t in sorted(drop):
            conn.execute(
                "MATCH (a:File {path: $p})-[e:IMPORTS]->(b:File {path: $t}) DELETE e",
                {"p": path, "t": t},
            )
        for t in sorted(add):
            conn.execute(
                "MATCH (a:File {path: $p}), (b:File {path: $t}) "
                "MERGE (a)-[:IMPORTS]->(b)",
                {"p": path, "t": t},
            )
        conn.execute("COMMIT")
        return unresolved
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
