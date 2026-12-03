"""Python pack resolution impl (language-abstraction.md §2): module-candidate
GENERATION + the one-hop __init__ re-export target lookup.

Moved out of zhao.resolve_modules so the language-specific behavior lives
behind the PythonPack contract; resolve_modules re-exports these names for the
unchanged ``zhao.resolve`` attribute surface. The selection ALGORITHM
(exactly-one-present + the single-dot package guard) stays language-neutral in
core (resolve_modules._map_python_module); PythonPack.map_module dispatches to
it. Pure over callbacks so the graph-backed resolve_ref and the bulk MapResolver
share it identically (m1.4 §2.1 shape identity).
"""

import posixpath

from zhao.packs import ExtractedImport


def module_candidates(file: str, module: str) -> list[str]:
    """Pure candidate list for a dotted Python module (m1.md §3.5, m3.md §3.1):
    a.b -> a/b.py or a/b/__init__.py, repo-root first then the importing file's
    directory, then ANCESTOR source roots (nearest first, up to the repo root).
    Single-dot relative (.mod) maps ONLY within the importing file's own package
    directory; multi-dot (..) never maps. Order is shared by the graph-backed
    mapper and the bulk map-backed mapper so both probe identically (m1.4 §2.1).
    Duplicate candidates (own dir / root reappear as ancestors) are dropped,
    first occurrence kept, so the exactly-one-candidate count is over distinct
    files."""
    if not module:
        return []
    file_dir = posixpath.dirname(file)
    if module.startswith("."):
        if module.startswith(".."):
            return []  # multi-dot relative: conservative, never maps
        rel = module[1:].replace(".", "/")
        if not rel:
            return []  # bare `from . import x`: no module file to map
        prefix = file_dir + "/" if file_dir else ""
        return [prefix + rel + ".py", prefix + rel + "/__init__.py"]
    rel = module.replace(".", "/")
    candidates = [rel + ".py", rel + "/__init__.py"]
    # src-layout (PEP 517 projects): `import pkg.mod` from tests/, eval/ or any
    # file outside src/ maps to src/pkg/mod.py. Still exactly-one-present.
    candidates += ["src/" + rel + ".py", "src/" + rel + "/__init__.py"]
    if file_dir:
        candidates += [file_dir + "/" + rel + ".py", file_dir + "/" + rel + "/__init__.py"]
    # M3.1 source roots: each ancestor dir of the importing file, nearest first.
    d = file_dir
    while d:
        candidates += [d + "/" + rel + ".py", d + "/" + rel + "/__init__.py"]
        d = posixpath.dirname(d)
    seen: set[str] = set()
    out: list[str] = []
    for cand in candidates:
        if cand not in seen:
            seen.add(cand)
            out.append(cand)
    return out


def reexport_ids(f: str, n: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
    """One-hop __init__ re-export lookup (m3.md §3.1). When the mapped file f
    does not DEFINE n but binds it via exactly one MODULE-LEVEL single-dot
    from-import, follow that ONE hop (exactly-one-candidate) to the original
    definition. Deeper chains, multi-dot, wildcard, ambiguous or untrackable
    bindings ⇒ [] (unresolved, zero-FP). The hop never recurses: the target is
    looked up with plain_ids only.

    plain_ids(f, n): direct DEFINES lookup (graph- or map-backed).
    analysis_for(f): the target file's Analysis, or None.
    hop_mapper(module): f-relative module -> unique file | None.
    """
    ids = plain_ids(f, n)
    if ids:
        return ids  # f defines n: no hop needed
    analysis = analysis_for(f)
    if analysis is None:
        return []
    bindings, import_sites = analysis.bindings, analysis.import_sites
    if bindings.module_other.get(n, 0) > 0:
        return []  # n rebound to an untrackable module-level value
    hops: list[ExtractedImport] = []
    for sb, _eb, imp in import_sites:
        # only MODULE-LEVEL imports re-export (function/class-local do not)
        if any(sc.start_byte <= sb < sc.end_byte for sc in bindings.functions):
            continue
        if any(cs.start_byte <= sb < cs.end_byte for cs in bindings.classes):
            continue
        if n in imp.names:
            hops.append(imp)
    if len(hops) != 1:
        return []  # no binding, or ambiguous (e.g. try/except fallbacks)
    imp = hops[0]
    if not imp.module or imp.module.startswith(".."):
        return []  # multi-dot relatives never map (conservative)
    # Single-dot relatives AND absolute imports re-export: `from pkg.impl import
    # f` in pkg/api.py makes `from pkg.api import f` reach pkg/impl.py. The hop
    # mapper is still exactly-one-present, so stdlib/third-party never maps.
    idx = imp.names.index(n)
    src = imp.source_names[idx] if idx < len(imp.source_names) else n
    target = hop_mapper(imp.module)
    if target is None:
        return []
    return plain_ids(target, src)
