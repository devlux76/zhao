"""Module->file mapping for resolution (m1.md §3.5, m3.md §3.1, m1.2.md §4).

Language-neutral SELECTION core of the language-pack abstraction
(language-abstraction.md §2). Candidate GENERATION and the import/re-export
target hop live behind the packs (zhao.packs.python_resolve /
zhao.resolve_ts) and are re-exported here so ``zhao.resolve``'s attribute
surface is unchanged; the shared exactly-one-present rule (Python) and the
first-present rule (TS, frozen m1.2) plus the presence probe stay here so the
graph-backed mappers and the bulk MapResolver cannot drift (m1.4 §2.1 shape
identity). ``graph`` is imported as a module and its attributes are accessed at
CALL time, keeping the graph <-> resolve import cycle safe in either order.
resolve.py re-exports every name defined here.
"""

import posixpath

from zhao import graph
from zhao.packs import ExtractedImport, get_pack
from zhao.packs.python_resolve import module_candidates as _module_candidates
from zhao.packs.python_resolve import reexport_ids as _reexport_ids
from zhao.resolve_ts import ts_module_candidates as _ts_module_candidates


def _exactly_one(candidates: list[str], exists) -> str | None:
    """Zero-FP module mapping (m3.md §3.1 I2): a file ONLY when EXACTLY ONE
    candidate is present; >1 ⇒ None (static sys.path order is unknowable —
    refuse, never guess). Replaces the old first-present-wins. ``exists`` is
    the caller's graph- or map-backed presence probe; candidates are already
    deduplicated by the pack's module_candidates."""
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


def _map_ts_module(file: str, module: str, exists) -> str | None:
    """Shared TS module->file rule (m1.2.md §4) for BOTH the graph-backed and
    bulk map-backed mappers: FIRST present candidate wins (frozen m1.2
    behavior — unlike Python's exactly-one). Candidate order comes from the TS
    pack's module_candidates."""
    for cand in _ts_module_candidates(file, module):
        if exists(cand):
            return cand
    return None


def _graph_exists(g: graph.Graph):
    """Core presence probe: is a candidate path present in the graph's CURRENT
    File set? Language-neutral; shared by every graph-backed mapper so the
    probe (not the candidate generation) stays in core.

    db6a7da: membership comes from ``graph.file_map`` (one cached File scan,
    maintained by every File writer) instead of one point query per candidate
    — the module-candidate explosion (every Elixir alias probes ~10 paths per
    ref) dominated the apply/undo reindex. Re-read per call, not captured:
    replace_file/remove_file may rebuild the cache dict between probes."""
    return lambda c: c in graph.file_map(g)


def _module_to_file(g: graph.Graph, file: str, module: str) -> str | None:
    """Map dotted module to the UNIQUE repo file present in the graph's CURRENT
    File set (m1.md §3.5, m3.md §3.1). Multiple present candidates ⇒ None."""
    return _map_python_module(file, module, _graph_exists(g))


def _ts_module_to_file(g: graph.Graph, file: str, module: str) -> str | None:
    """Map a TS module specifier to a walk-present repo file (m1.2.md §4)."""
    return _map_ts_module(file, module, _graph_exists(g))


def _pack_for_lang(lang: str | None):
    """Registry lookup by stored language id; None if unsupported. The core's
    pack-dispatch seam — unsupported language ⇒ None ⇒ resolution None."""
    try:
        return get_pack(lang)
    except KeyError:
        return None


# --- indexed module mapping (bug 9fae8d0) ------------------------------------
# Elixir has no file-naming rule: a module may live in any .ex/.exs file, and
# several modules share one file (second/nested defmodules, .exs tests). Packs
# that opt in via ``uses_indexed_modules`` resolve module -> file from the
# defmodule rows the INDEX already holds; the naming convention stays the
# fallback. Language dispatch stays on the pack flag/attribute — no ``lang``
# string branch (language-abstraction.md §2).

_MODULE_ROWS = (
    "MATCH (f:File)-[:DEFINES]->(s:Symbol) WHERE f.lang = $lang "
    "AND s.kind = 'module' RETURN s.name_path, f.path"
)


def indexed_module_paths(rows) -> dict[str, set[str]]:
    """Index module name_path -> defining paths, deduplicating same-file blocks."""
    paths: dict[str, set[str]] = {}
    for name, path in rows:
        paths.setdefault(name, set()).add(path)
    return paths


def modules_by_file(g: graph.Graph, lang: str) -> dict[str, set[str]]:
    """path -> indexed module names it defines, for one language (9fae8d0)."""
    out: dict[str, set[str]] = {}
    for name, path in graph._rows(g, _MODULE_ROWS, {"lang": lang}):
        out.setdefault(path, set()).add(name)
    return out


def defined_modules(pack, symbols) -> set[str]:
    """Module names a file's extracted symbols define, for indexed-module packs."""
    if not getattr(pack, "uses_indexed_modules", False):
        return set()
    return {s.name_path for s in symbols if s.kind == "module"}


def _mapped_module(pack, file, module, exists, module_paths) -> str | None:
    """module -> file: the indexed defmodule when the pack maps by index
    (unique defining file; several ⇒ refuse, I2 zero-FP), otherwise — or when
    the index is silent — the pack's own selection (exactly-one/first-present
    over module_candidates)."""
    if getattr(pack, "uses_indexed_modules", False) and module_paths:
        paths = module_paths.get(module)
        if paths:
            return next(iter(paths)) if len(paths) == 1 else None
    return pack.map_module(file, module, exists)


def _graph_mapped_module(g, pack, file: str, module: str) -> str | None:
    """Graph-path mapper with the 9fae8d0 index lookup, inside the db6a7da
    per-generation memo: the module rows are re-queried once per generation
    and language (any File/Symbol write bumps _files_gen)."""
    if g._files_gen != g._map_memo_gen:
        g._map_memo_gen = g._files_gen
        g._map_memo = {}
        g._module_paths = {}
    memo = g._map_memo.setdefault((file, pack.language_id), {})
    if module not in memo:
        paths = None
        if getattr(pack, "uses_indexed_modules", False):
            paths = g._module_paths.get(pack.language_id)
            if paths is None:
                paths = indexed_module_paths(
                    graph._rows(g, _MODULE_ROWS, {"lang": pack.language_id})
                )
                g._module_paths[pack.language_id] = paths
        memo[module] = _mapped_module(
            pack, file, module, _graph_exists(g), paths
        )
    return memo[module]


def _module_mapper(g: graph.Graph, path: str):
    """Pick the module->file mapper for a stored file's language, pack-dispatched
    (no ``lang`` string branch): the pack's map_module selects the shared core
    selection rule. Unsupported language ⇒ a mapper that returns None."""
    lang_rows = graph._rows(g, "MATCH (f:File {path: $p}) RETURN f.lang", {"p": path})
    lang = lang_rows[0][0] if lang_rows else None
    pack = _pack_for_lang(lang)

    def mapper(g_: graph.Graph, file: str, module: str) -> str | None:
        if pack is None:
            return None
        return _graph_mapped_module(g_, pack, file, module)

    return mapper


def _imports_mapped_fn(g: graph.Graph, path: str):
    """Pure view of ``_imports_edges`` (db6a7da): returns a callable
    ``module -> mapped file | None`` for the stored file's language pack,
    WITHOUT writing edges. One lang probe per file; the exists probe is the
    cached File set, so diffing IMPORTS targets costs in-memory work only."""
    lang_rows = graph._rows(g, "MATCH (f:File {path: $p}) RETURN f.lang", {"p": path})
    lang = lang_rows[0][0] if lang_rows else None
    pack = _pack_for_lang(lang)
    if pack is None:
        return lambda module: None
    return lambda module: _graph_mapped_module(g, pack, path, module)


def _imports_edges(g: graph.Graph, path: str, imports: list[ExtractedImport]) -> None:
    mapper = _imports_mapped_fn(g, path)
    for imp in imports:
        target = mapper(imp.module)
        if target is not None:
            g.conn.execute(
                "MATCH (a:File {path: $p}), (b:File {path: $t}) "
                "MERGE (a)-[:IMPORTS]->(b)",
                {"p": path, "t": target},
            )
