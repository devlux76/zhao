"""Digest-keyed binding/import analysis cache for resolution (m1.3.md §2).

Split out of resolve.py (500-line hook limit) to make headroom for the
language-pack abstraction. ``graph`` is imported as a module and its
attributes are accessed at CALL time, keeping the graph <-> resolve import
cycle safe in either order. resolve.py re-exports every name defined here.
"""

from collections import OrderedDict

from zhao import graph
from zhao.packs import Analysis, get_pack, grammar_suffix, parse_source


# Digest-keyed (bindings, imports) analysis cache (m1.3.md §2; M1.1 review
# minor #11): resolve_ref used to reparse + reanalyze the file for EVERY ref.
# The analysis is a pure function of the source bytes, whose sha256 the File
# node already stores — so it is cached under (lang, suffix, digest); the suffix
# keeps .ts and .tsx apart (same lang, different grammar). A cache hit is
# behavior-identical to reparsing the same bytes with the same grammar; a
# miss falls back to the exact former path (source recovery -> parse ->
# analyze). Bounded LRU, in-memory only, never written to disk. The cached
# values are frozen dataclasses / tuples of frozen ExtractedImports and are
# only ever READ by resolution (_visible_imports builds a fresh list).
_ANALYSIS_CACHE_MAX = 256
_ANALYSIS_CACHE: OrderedDict[tuple[str, str, str], Analysis] = OrderedDict()


def analysis_key(lang: str, file: str, digest: str) -> tuple[str, str, str]:
    """(lang, suffix, digest): the grammar is chosen by suffix (.ts vs .tsx),
    so identical bytes under two suffixes must not share an analysis."""
    return (lang, grammar_suffix(file), digest)


def _analysis_for(g: graph.Graph, file: str, lang: str, digest: str):
    """The pack's uniform Analysis for a stored file's exact bytes, or None.

    Analysis.exports is a TSExports for TypeScript (m3.md §3.5), None for
    Python. None means unrecoverable source (no cache, no hash-verified disk
    copy) — resolution conservatively returns None, exactly as before the cache
    existed. The binding/import/export analysis is dispatched through the pack
    (pack.analyze), so no ``lang`` branch lives here (language-abstraction.md §2).
    """
    key = analysis_key(lang, file, digest)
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
    analysis = pack.analyze(tree)
    _ANALYSIS_CACHE[key] = analysis
    _ANALYSIS_CACHE.move_to_end(key)
    while len(_ANALYSIS_CACHE) > _ANALYSIS_CACHE_MAX:
        _ANALYSIS_CACHE.popitem(last=False)
    return analysis
