"""TS-specific rule-2 target lookup (m3.md §3.5, bugs ae74488 / fb814aa).

Split out of resolve.py to keep both files under the 500-line hook limit.
A named import may only bind a NAMED export of the target module; a default
export's internal name is invisible to ``import { n }`` (ae74488). Re-export
chains (``export { n } from './m'``) follow ONE hop to the original definition
(fb814aa). Pure over callbacks so the graph-backed resolve_ref and the bulk
MapResolver share it identically (m1.4 §2.1 shape identity).
"""


def ts_target_ids(f, n, plain_ids, analysis_for, hop_mapper):
    """Symbol ids a TS import of name ``n`` from module-file ``f`` may bind.

    plain_ids(f, n): direct DEFINES lookup. analysis_for(f): the target file's
    (bindings, import_sites, exports) analysis, or None. hop_mapper(module):
    f-relative module -> unique present file | None. Conservative (zero-FP):
    unrecoverable source, non-exported names and ambiguous hops ⇒ [].
    """
    analysis = analysis_for(f)
    if analysis is None:
        return []
    exports = analysis[2]
    if exports is None:
        return []
    if n == "default":
        # A default import binds the default-export symbol by its internal name.
        if exports.default_name is None:
            return []
        return plain_ids(f, exports.default_name)
    if n in exports.named:
        ids = plain_ids(f, n)
        if ids:
            return ids  # f defines n locally (export decl or local export clause)
    # Re-export hop: export { n } from './m' / export { src as n } from './m'.
    hops = [imp for imp in exports.reexports if n in imp.names]
    if len(hops) != 1:
        return []  # no re-export, or ambiguous (zero-FP)
    imp = hops[0]
    idx = imp.names.index(n)
    src = imp.source_names[idx] if idx < len(imp.source_names) else n
    target = hop_mapper(imp.module)
    if target is None:
        return []
    return plain_ids(target, src)