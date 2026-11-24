"""Resolution machinery for the Ladybug store (m1.md §3.5, m1.2.md §5).

Split out of graph.py (500-line hook limit); graph.py re-exports every name
defined here, so ``from glyphon.graph import resolve_ref`` keeps working.
``graph`` is imported as a module and its attributes are accessed at CALL
time, keeping the graph <-> resolve import cycle safe in either order.

The module->file mapping layer lives in glyphon.resolve_modules and the
digest-keyed binding analysis in glyphon.resolve_analysis (500-line hook
headroom); every moved name is re-exported below so ``glyphon.resolve``'s
attribute surface is unchanged.
"""

from glyphon import graph
from glyphon.packs import ExtractedImport, ExtractedRef
from glyphon.resolve_analysis import (
    _ANALYSIS_CACHE,
    _ANALYSIS_CACHE_MAX,
    _analysis_for,
)
from glyphon.resolve_modules import (
    _exactly_one,
    _imports_edges,
    _map_python_module,
    _module_candidates,
    _module_mapper,
    _module_to_file,
    _package_init,
    _reexport_ids,
    _ts_module_candidates,
    _ts_module_to_file,
)
from glyphon.resolve_ts import ts_target_ids


def _resolve_core(ref: ExtractedRef, analysis, syms, mapper, target_ids) -> int | None:
    """Pure resolution rule engine (m1.md §3.5, m1.2.md §5b) — ONE implementation
    shared by the graph-backed resolve_ref and the bulk path's MapResolver
    (m1.4 §2.1), so the two paths cannot drift apart.

    ref: a "call" ref with a non-empty dot-free target_name (callers pre-check).
    analysis: (bindings, import_sites) for the ref's file's exact bytes.
    syms: [(symbol_id, name_path)] of the ref's OWN file.
    mapper: module -> repo file path | None (exactly-one present candidate).
    target_ids: (file, name_path) -> iterable of symbol ids (may follow ONE
        __init__ re-export hop; see _reexport_ids).
    """
    t = ref.target_name
    bindings, import_sites = analysis[0], analysis[1]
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

    def plain_ids(f: str, n: str) -> list[int]:
        return [
            sid
            for sid, np in graph._rows(
                g,
                "MATCH (f:File {path: $p})-[:DEFINES]->(s:Symbol) RETURN s.id, s.name_path",
                {"p": f},
            )
            if np == n
        ]

    if lang == "python":

        def analysis_for(f: str):
            rows = graph._rows(
                g, "MATCH (f:File {path: $p}) RETURN f.lang, f.sha256", {"p": f}
            )
            if not rows or rows[0][0] != "python":
                return None
            return _analysis_for(g, f, rows[0][0], rows[0][1])

        def target_ids(f: str, n: str) -> list[int]:
            return _reexport_ids(
                f, n, plain_ids, analysis_for, lambda m: _module_to_file(g, f, m)
            )

    else:

        def analysis_for(f: str):
            rows = graph._rows(
                g, "MATCH (f:File {path: $p}) RETURN f.lang, f.sha256", {"p": f}
            )
            if not rows or rows[0][0] != "typescript":
                return None
            return _analysis_for(g, f, rows[0][0], rows[0][1])

        def target_ids(f: str, n: str) -> list[int]:
            return ts_target_ids(
                f, n, plain_ids, analysis_for, lambda m: _ts_module_to_file(g, f, m)
            )

    return _resolve_core(ref, analysis, syms, lambda m: mapper(g, file, m), target_ids)


class MapResolver:
    """Resolution over in-memory maps for the bulk cold path (m1.4 §2.1).

    Mirrors resolve_ref's graph lookups exactly — same rule engine
    (_resolve_core), same module-candidate order, same exactly-one-candidate
    mapping for Python (first-present for TS) — but answers from maps built
    once from the staged extraction instead of per-ref graph queries.
    file_meta: rel -> (lang, sha256); file_symbols: rel -> [(symbol_id,
    name_path)]; analyses: (lang, sha256) -> (bindings, import_sites, exports)
    (exports is a TSExports for TypeScript, None for Python; m3.md §3.5).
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

    def map_module(self, file: str, module: str) -> str | None:
        """module -> unique present file for ``file``'s language (m3.md §3.1).
        Python: exactly-one-candidate (I2 zero-FP). TS: first-present (frozen
        m1.2 behavior). Shared by resolve()'s rule-2 mapper AND bulk IMPORTS
        staging so the cold and per-file graphs stay shape-identical."""
        meta = self.file_meta.get(file)
        if meta is None:
            return None
        lang = meta[0]
        if lang == "typescript":
            for cand in _ts_module_candidates(file, module):
                if cand in self.file_paths:
                    return cand
            return None
        return _map_python_module(file, module, lambda c: c in self.file_paths)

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

        def plain_ids(f: str, n: str) -> list[int]:
            return self._by_name.get((f, n), [])

        if lang == "python":

            def analysis_for(f: str):
                meta = self.file_meta.get(f)
                if meta is None or meta[0] != "python":
                    return None
                return self.analyses.get(meta)

            def target_ids(f: str, n: str) -> list[int]:
                return _reexport_ids(
                    f, n, plain_ids, analysis_for, lambda m: self.map_module(f, m)
                )

        else:

            def analysis_for(f: str):
                meta = self.file_meta.get(f)
                if meta is None or meta[0] != "typescript":
                    return None
                return self.analyses.get(meta)

            def target_ids(f: str, n: str) -> list[int]:
                return ts_target_ids(
                    f, n, plain_ids, analysis_for, lambda m: self.map_module(f, m)
                )

        return _resolve_core(
            ref, analysis, syms, lambda m: self.map_module(file, m), target_ids
        )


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
