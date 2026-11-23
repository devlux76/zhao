"""Resolution machinery for the Ladybug store (m1.md §3.5, m1.2.md §5).

Split out of graph.py (500-line hook limit); graph.py re-exports every name
defined here, so ``from glyphon.graph import resolve_ref`` keeps working.
``graph`` is imported as a module and its attributes are accessed at CALL
time, keeping the graph <-> resolve import cycle safe in either order.
"""

import posixpath
from collections import OrderedDict

from glyphon import graph
from glyphon.packs import (
    ExtractedImport,
    ExtractedRef,
    get_pack,
    parse_source,
)


def _module_candidates(file: str, module: str) -> list[str]:
    """Pure candidate list for a dotted Python module (m1.md §3.5): a.b ->
    a/b.py or a/b/__init__.py, repo-root first then the importing file's
    directory. Relative modules (leading dots) never map in M1.1. Shared by
    the graph-backed mapper and the bulk path's map-backed mapper so both
    probe candidates in the exact same order (m1.4 §2.1)."""
    if not module or module.startswith("."):
        return []
    rel = module.replace(".", "/")
    candidates = [rel + ".py", rel + "/__init__.py"]
    file_dir = posixpath.dirname(file)
    if file_dir:
        candidates += [file_dir + "/" + rel + ".py", file_dir + "/" + rel + "/__init__.py"]
    return candidates


def _module_to_file(g: graph.Graph, file: str, module: str) -> str | None:
    """Map dotted module to a repo file present in the graph (m1.md §3.5)."""
    for cand in _module_candidates(file, module):
        if graph._rows(g, "MATCH (f:File {path: $p}) RETURN f.path", {"p": cand}):
            return cand
    return None


def _ts_module_candidates(file: str, module: str) -> list[str]:
    """Pure candidate list for a TS module specifier (m1.2.md §4).

    Relative (./x, ../x): resolve against the importing file's dir, then try
    x.ts, x.tsx, x/index.ts, x/index.tsx. Bare (pkg/sub): repo-root ONLY —
    node_modules is out of scope and never guessed. First present file wins.
    """
    if not module:
        return []
    if module.startswith("./") or module.startswith("../") or module in (".", ".."):
        base = posixpath.dirname(file)
        target = posixpath.normpath(posixpath.join(base, module))
        return [target + ".ts", target + ".tsx", target + "/index.ts", target + "/index.tsx"]
    return [module + ".ts", module + ".tsx", module + "/index.ts", module + "/index.tsx"]


def _ts_module_to_file(g: graph.Graph, file: str, module: str) -> str | None:
    """Map a TS module specifier to a walk-present repo file (m1.2.md §4)."""
    for cand in _ts_module_candidates(file, module):
        if graph._rows(g, "MATCH (f:File {path: $p}) RETURN f.path", {"p": cand}):
            return cand
    return None


def _module_mapper(g: graph.Graph, path: str):
    """Pick the module->file mapper for a stored file's language."""
    lang_rows = graph._rows(g, "MATCH (f:File {path: $p}) RETURN f.lang", {"p": path})
    lang = lang_rows[0][0] if lang_rows else None
    return _ts_module_to_file if lang == "typescript" else _module_to_file


def _imports_edges(g: graph.Graph, path: str, imports: list[ExtractedImport]) -> None:
    mapper = _module_mapper(g, path)
    for imp in imports:
        target = mapper(g, path, imp.module)
        if target is not None:
            g.conn.execute(
                "MATCH (a:File {path: $p}), (b:File {path: $t}) "
                "MERGE (a)-[:IMPORTS]->(b)",
                {"p": path, "t": target},
            )


# Digest-keyed (bindings, imports) analysis cache (m1.3.md §2; M1.1 review
# minor #11): resolve_ref used to reparse + reanalyze the file for EVERY ref.
# The analysis is a pure function of the source bytes, whose sha256 the File
# node already stores — so it is cached under (lang, digest). A cache hit is
# behavior-identical to reparsing the same bytes with the same grammar; a
# miss falls back to the exact former path (source recovery -> parse ->
# analyze). Bounded LRU, in-memory only, never written to disk. The cached
# values are frozen dataclasses / tuples of frozen ExtractedImports and are
# only ever READ by resolution (_visible_imports builds a fresh list).
_ANALYSIS_CACHE_MAX = 256
_ANALYSIS_CACHE: OrderedDict[tuple[str, str], tuple] = OrderedDict()


def _analysis_for(g: graph.Graph, file: str, lang: str, digest: str):
    """(bindings, import_sites) for a stored file's exact bytes, or None.

    None means the source cannot be recovered (no cache, no hash-verified
    disk copy) — resolution must conservatively return None, exactly as
    before the cache existed.
    """
    key = (lang, digest)
    cached = _ANALYSIS_CACHE.get(key)
    if cached is not None:
        _ANALYSIS_CACHE.move_to_end(key)
        return cached
    source = graph._source_for(g, file, digest)
    if source is None:
        return None
    try:
        pack = get_pack(lang)
    except KeyError:
        return None
    if lang == "python":
        from glyphon.packs.python import analyze_bindings, analyze_imports
    else:
        from glyphon.packs.typescript import analyze_bindings, analyze_imports
    tree = parse_source(pack, file, source)
    bindings = analyze_bindings(tree)
    import_sites = analyze_imports(tree)
    _ANALYSIS_CACHE[key] = (bindings, import_sites)
    _ANALYSIS_CACHE.move_to_end(key)
    while len(_ANALYSIS_CACHE) > _ANALYSIS_CACHE_MAX:
        _ANALYSIS_CACHE.popitem(last=False)
    return bindings, import_sites


def _resolve_core(ref: ExtractedRef, analysis, syms, mapper, target_ids) -> int | None:
    """Pure resolution rule engine (m1.md §3.5, m1.2.md §5b) — ONE implementation
    shared by the graph-backed resolve_ref and the bulk path's MapResolver
    (m1.4 §2.1), so the two paths cannot drift apart.

    ref: a "call" ref with a non-empty dot-free target_name (callers pre-check).
    analysis: (bindings, import_sites) for the ref's file's exact bytes.
    syms: [(symbol_id, name_path)] of the ref's OWN file.
    mapper: module -> repo file path | None (first present candidate).
    target_ids: (file, name_path) -> iterable of symbol ids.
    """
    t = ref.target_name
    bindings, import_sites = analysis
    # m1.2.md §5b.3: rule-1 conflict and rule-2 lookup see only imports
    # VISIBLE in the ref's scope chain (module-level + enclosing functions).
    imports = _visible_imports(bindings, import_sites, ref)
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
    analysis itself is cached per (lang, digest) so a file with N refs is
    parsed once, not N times (m1.3.md §2).

    Symbol lookups traverse File-[:DEFINES]->Symbol instead of scanning
    Symbol.file (m1.4 §2.2: ladybug 0.22.3 has no secondary indexes — probed
    "HASH indexes are currently supported only on node primary keys"). Every
    stored Symbol has exactly one DEFINES edge from its File (maintained by
    replace_file/remove_file/bulk load), so the traversal returns the exact
    same candidate set as the former property scan, ~100× cheaper at 10k.
    """
    if ref.kind != "call":
        return None
    t = ref.target_name
    if not t or "." in t:
        return None
    frows = graph._rows(
        g, "MATCH (f:File {path: $p}) RETURN f.lang, f.sha256", {"p": file}
    )
    if not frows:
        return None
    lang, digest = frows[0]
    if lang not in ("python", "typescript"):
        return None  # other languages unresolved at M1.2
    analysis = _analysis_for(g, file, lang, digest)
    if analysis is None:
        return None
    syms = graph._rows(
        g,
        "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) RETURN s.id, s.name_path",
        {"p": file},
    )
    mapper = _ts_module_to_file if lang == "typescript" else _module_to_file

    def target_ids(f: str, n: str) -> list[int]:
        return [
            sid
            for sid, np in graph._rows(
                g,
                "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) RETURN s.id, s.name_path",
                {"p": f},
            )
            if np == n
        ]

    return _resolve_core(ref, analysis, syms, lambda m: mapper(g, file, m), target_ids)


class MapResolver:
    """Resolution over in-memory maps for the bulk cold path (m1.4 §2.1).

    Mirrors resolve_ref's graph lookups exactly — same rule engine
    (_resolve_core), same module-candidate order, same first-present-wins
    mapping — but answers from maps built once from the staged extraction
    instead of per-ref graph queries. file_meta: rel -> (lang, sha256);
    file_symbols: rel -> [(symbol_id, name_path)]; analyses:
    (lang, sha256) -> (bindings, import_sites).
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

    def resolve(self, file: str, ref: ExtractedRef) -> int | None:
        if ref.kind != "call":
            return None
        t = ref.target_name
        if not t or "." in t:
            return None
        meta = self.file_meta.get(file)
        if meta is None:
            return None
        lang, digest = meta
        if lang not in ("python", "typescript"):
            return None
        analysis = self.analyses.get((lang, digest))
        if analysis is None:
            return None
        syms = self.file_symbols.get(file, [])
        candidates = _ts_module_candidates if lang == "typescript" else _module_candidates

        def mapper(module: str) -> str | None:
            for cand in candidates(file, module):
                if cand in self.file_paths:
                    return cand
            return None

        def target_ids(f: str, n: str) -> list[int]:
            return self._by_name.get((f, n), [])

        return _resolve_core(ref, analysis, syms, mapper, target_ids)


def _visible_imports(bindings, import_sites, ref: ExtractedRef) -> list[ExtractedImport]:
    """Imports visible in the ref's scope chain (m1.2.md §5b.3).

    A module-level import (no enclosing function scope) is visible everywhere.
    A function-local import is visible only to refs inside that same function
    scope (or nested within it) — a local import in sibling function g must
    not block or feed resolution of a call in f.
    """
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