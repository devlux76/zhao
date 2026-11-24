"""Digest-keyed binding/import analysis cache for resolution (m1.3.md §2).

Split out of resolve.py (500-line hook limit) to make headroom for the
language-pack abstraction. ``graph`` is imported as a module and its
attributes are accessed at CALL time, keeping the graph <-> resolve import
cycle safe in either order. resolve.py re-exports every name defined here.
"""

from collections import OrderedDict

from glyphon import graph
from glyphon.packs import get_pack, parse_source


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
    """(bindings, import_sites, exports) for a stored file's exact bytes, or None.

    exports is TSExports for TypeScript (m3.md §3.5), None for Python. None
    means unrecoverable source (no cache, no hash-verified disk copy) —
    resolution conservatively returns None, exactly as before the cache existed.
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
    tree = parse_source(pack, file, source)
    if lang == "python":
        from glyphon.packs.python import analyze_bindings, analyze_imports
        exports = None
    else:
        from glyphon.packs.typescript import analyze_bindings, analyze_exports, analyze_imports
        exports = analyze_exports(tree)
    bindings = analyze_bindings(tree)
    import_sites = analyze_imports(tree)
    analysis = (bindings, import_sites, exports)
    _ANALYSIS_CACHE[key] = analysis
    _ANALYSIS_CACHE.move_to_end(key)
    while len(_ANALYSIS_CACHE) > _ANALYSIS_CACHE_MAX:
        _ANALYSIS_CACHE.popitem(last=False)
    return analysis
