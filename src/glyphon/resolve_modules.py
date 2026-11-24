"""Module->file mapping for resolution (m1.md §3.5, m3.md §3.1, m1.2.md §4).

Split out of resolve.py (500-line hook limit) to make headroom for the
language-pack abstraction. Pure candidate/mapping helpers shared by the
graph-backed mappers and the bulk MapResolver, plus the one-hop __init__
re-export lookup (_reexport_ids). ``graph`` is imported as a module and its
attributes are accessed at CALL time, keeping the graph <-> resolve import
cycle safe in either order. resolve.py re-exports every name defined here.
"""

import posixpath

from glyphon import graph
from glyphon.packs import ExtractedImport


def _module_candidates(file: str, module: str) -> list[str]:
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


def _exactly_one(candidates: list[str], exists) -> str | None:
    """Zero-FP module mapping (m3.md §3.1 I2): a file ONLY when EXACTLY ONE
    candidate is present; >1 ⇒ None (static sys.path order is unknowable —
    refuse, never guess). Replaces the old first-present-wins. ``exists`` is
    the caller's graph- or map-backed presence probe; candidates are already
    deduplicated by _module_candidates."""
    present = [c for c in candidates if exists(c)]
    return present[0] if len(present) == 1 else None


def _package_init(file: str) -> str:
    """The importing file's own package marker: <dir>/__init__.py (root:
    __init__.py). A single-dot relative import is only meaningful inside a
    real package (m3.md §3.1)."""
    d = posixpath.dirname(file)
    return d + "/__init__.py" if d else "__init__.py"


def _map_python_module(file: str, module: str, exists) -> str | None:
    """Shared Python module->file rule (m3.md §3.1) for BOTH the graph-backed
    and bulk map-backed mappers, so they cannot drift (m1.4 §2.1 shape identity).
    Single-dot relatives map only when the importing file's own dir IS a package
    (its __init__.py present) — a root-level module's `from .x` has no package
    and stays unresolved (frozen M1 rel.py). Then exactly-one-candidate (I2)."""
    if module.startswith(".") and not module.startswith(".."):
        if not exists(_package_init(file)):
            return None
    return _exactly_one(_module_candidates(file, module), exists)


def _module_to_file(g: graph.Graph, file: str, module: str) -> str | None:
    """Map dotted module to the UNIQUE repo file present in the graph's CURRENT
    File set (m1.md §3.5, m3.md §3.1). Multiple present candidates ⇒ None."""
    return _map_python_module(
        file,
        module,
        lambda c: bool(graph._rows(g, "MATCH (f:File {path: $p}) RETURN f.path", {"p": c})),
    )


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


def _reexport_ids(f: str, n: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
    """One-hop __init__ re-export lookup (m3.md §3.1). When the mapped file f
    does not DEFINE n but binds it via exactly one MODULE-LEVEL single-dot
    from-import, follow that ONE hop (exactly-one-candidate) to the original
    definition. Deeper chains, multi-dot, wildcard, ambiguous or untrackable
    bindings ⇒ [] (unresolved, zero-FP). The hop never recurses: the target is
    looked up with plain_ids only.

    plain_ids(f, n): direct DEFINES lookup (graph- or map-backed).
    analysis_for(f): (bindings, import_sites) for f's exact bytes, or None.
    hop_mapper(module): f-relative module -> unique file | None.
    """
    ids = plain_ids(f, n)
    if ids:
        return ids  # f defines n: no hop needed
    analysis = analysis_for(f)
    if analysis is None:
        return []
    bindings, import_sites = analysis[0], analysis[1]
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
    if not imp.module.startswith(".") or imp.module.startswith(".."):
        return []  # only single-dot relatives re-export within the package
    idx = imp.names.index(n)
    src = imp.source_names[idx] if idx < len(imp.source_names) else n
    target = hop_mapper(imp.module)
    if target is None:
        return []
    return plain_ids(target, src)
