"""Conservative zero-false-positive resolution engine for Zhao v2.

Shared identically by cold bulk loading (:class:`MapResolver`) and incremental
graph resolution (:func:`resolve_ref`, :func:`refresh_resolution`). Dispatches
exclusively through :class:`zhao.sdk.BaseLanguagePack` methods and attributes —
zero language names, extensions, or ``getattr`` probes.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Sequence

from zhao.plugins import PackRegistry, get_pack
from zhao.sdk import (
    EXTERNAL_REF_KIND,
    Analysis,
    BaseLanguagePack,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
)
from zhao.store import (
    RESOLVABLE_REF_KINDS,
    GraphStore,
    Snapshot,
    analyze_cached,
    current_conn,
    current_snapshot,
    defs_map,
    file_map,
    file_meta_map,
    grammar_suffix,
    rows,
    set_resolved,
    source_for_file,
    write_tx,
)

_MODULE_ROWS = (
    "MATCH (f:File)-[:DEFINES]->(s:Symbol) WHERE f.lang = $lang "
    "AND s.kind = 'module' RETURN s.name_path, f.path"
)


def indexed_module_paths(pairs: Iterable[Sequence[str]]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for name, path in pairs:
        out.setdefault(name, set()).add(path)
    return out


def modules_by_file(store: GraphStore, lang: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for name, path in rows(store, _MODULE_ROWS, {"lang": lang}):
        out.setdefault(path, set()).add(name)
    return out


def defined_modules(
    pack: BaseLanguagePack, symbols: Sequence[ExtractedSymbol]
) -> set[str]:
    if not pack.uses_indexed_modules:
        return set()
    return {s.name_path for s in symbols if s.kind == "module"}


def _mapped_module(
    pack: BaseLanguagePack,
    file: str,
    module: str,
    exists: Callable[[str], bool],
    module_paths: dict[str, set[str]] | None,
) -> str | None:
    if pack.uses_indexed_modules and module_paths:
        paths = module_paths.get(module)
        if paths:
            return next(iter(paths)) if len(paths) == 1 else None
    return pack.map_module(file, module, exists)


def _snap_mapped_module(
    store: GraphStore, snap: Snapshot, pack: BaseLanguagePack, file: str, module: str
) -> str | None:
    """graph_mapped_module against a read snapshot: memos live in ``snap.memo``."""
    files = file_map(store)  # takes snap.lock itself; must run before we hold it
    with snap.lock:
        memo = snap.memo.setdefault("map_memo", {}).setdefault((file, pack.language_id), {})
        if module not in memo:
            paths = None
            if pack.uses_indexed_modules:
                module_paths = snap.memo.setdefault("module_paths", {})
                paths = module_paths.get(pack.language_id)
                if paths is None:
                    paths = indexed_module_paths(
                        rows(store, _MODULE_ROWS, {"lang": pack.language_id})
                    )
                    module_paths[pack.language_id] = paths
            memo[module] = _mapped_module(
                pack, file, module, lambda cand: cand in files, paths
            )
        return memo[module]


def graph_mapped_module(
    store: GraphStore, pack: BaseLanguagePack, file: str, module: str
) -> str | None:
    with store.lock:
        snap = current_snapshot(store)
        if snap is not None:
            return _snap_mapped_module(store, snap, pack, file, module)
        if store._files_gen != store._map_memo_gen or store._map_memo is None:
            store._map_memo_gen = store._files_gen
            store._map_memo = {}
            store._module_paths = {}
        memo = store._map_memo.setdefault((file, pack.language_id), {})
        if module not in memo:
            paths = None
            if pack.uses_indexed_modules:
                assert store._module_paths is not None
                paths = store._module_paths.get(pack.language_id)
                if paths is None:
                    paths = indexed_module_paths(
                        rows(store, _MODULE_ROWS, {"lang": pack.language_id})
                    )
                    store._module_paths[pack.language_id] = paths
            memo[module] = _mapped_module(
                pack,
                file,
                module,
                lambda cand: cand in file_map(store),
                paths,
            )
        return memo[module]


def imports_mapper_for(
    store: GraphStore,
    path: str,
    pack_registry: PackRegistry | None = None,
) -> Callable[[str], str | None]:
    meta = file_meta_map(store).get(path)
    lang = meta[0] if meta is not None else None
    pack = get_pack(lang, pack_registry) if lang is not None else None
    if pack is None:
        return lambda _mod: None
    return lambda mod: graph_mapped_module(store, pack, path, mod)


def _visible_imports(
    analysis: Analysis,
    ref: ExtractedRef,
    vcache: dict[int, Any] | None = None,
) -> list[ExtractedImport]:
    bindings, import_sites = analysis.bindings, analysis.import_sites
    if vcache is None:
        visible: list[ExtractedImport] = []
        for sb, _eb, imp in import_sites:
            enc = None
            for sc in bindings.functions:
                if sc.start_byte <= sb < sc.end_byte:
                    if enc is None or sc.start_byte > enc.start_byte:
                        enc = sc
            if enc is None or (enc.start_byte <= ref.start_byte < enc.end_byte):
                visible.append(imp)
        return visible
    # Analyses may share one bindings object with different import sites, so
    # key by the complete analysis identity and keep a strong reference to it.
    key = id(analysis)
    hit = vcache.get(key)
    if hit is None or hit[0] is not analysis:
        module_sites: list[ExtractedImport] = []
        # Scope objects (pack-owned) need not be hashable; key buckets by identity.
        by_scope: dict[int, tuple[Any, list[ExtractedImport]]] = {}
        for sb, _eb, imp in import_sites:
            enc = None
            for sc in bindings.functions:
                if sc.start_byte <= sb < sc.end_byte:
                    if enc is None or sc.start_byte > enc.start_byte:
                        enc = sc
            if enc is None:
                module_sites.append(imp)
            else:
                bucket = by_scope.get(id(enc))
                if bucket is None:
                    bucket = (enc, [])
                    by_scope[id(enc)] = bucket
                bucket[1].append(imp)
        hit = (analysis, module_sites, by_scope)
        if len(vcache) > 512:
            vcache.clear()
        vcache[key] = hit
    visible = list(hit[1])
    for sc, sites in hit[2].values():
        if sc.start_byte <= ref.start_byte < sc.end_byte:
            visible.extend(sites)
    return visible


def resolve_core(
    ref: ExtractedRef,
    analysis: Analysis,
    syms: Sequence[tuple[int, str]],
    mapper: Callable[[str], str | None],
    target_ids: Callable[[str, str], Sequence[int]],
    vcache: dict[int, Any] | None = None,
) -> int | None:
    """Pure conservative zero-false-positive resolution rule engine."""
    t = ref.target_name
    bindings = analysis.bindings
    imports = _visible_imports(analysis, ref, vcache)

    # Rule 0a: enclosing function scope local/param/star shadow.
    for scope in bindings.functions:
        if scope.start_byte <= ref.start_byte < scope.end_byte:
            if t in scope.names or scope.has_star:
                return None

    # Rule 0b: class-body shadow when ref sits directly in the class body.
    if ref.in_symbol is not None:
        for cs in bindings.classes:
            if (
                cs.start_byte <= ref.start_byte < cs.end_byte
                and ref.in_symbol == cs.name_path
                and t in cs.names
            ):
                return None

    # Rule 0c: module-level rebinding or duplicate definition ambiguity.
    if bindings.module_other.get(t, 0) > 0 or bindings.module_defs.get(t, 0) > 1:
        return None

    # Rule 1: same-file scope-aware definition match.
    ref_scope = (
        ref.in_symbol.rsplit("/", 1)[0]
        if ref.in_symbol and "/" in ref.in_symbol
        else ""
    )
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
        if any(t in imp.names or "*" in imp.names for imp in imports):
            return None
        return eligible[0]
    if len(eligible) > 1:
        return None

    # Rule 2: cross-file import / re-export hop; refuse unless exactly one
    # visible import can bind `t` (an unindexed module or star import still
    # competes, so a known plus unknown candidate never resolves).
    matching = [imp for imp in imports if t in imp.names or "*" in imp.names]
    if len(matching) != 1:
        return None
    imp = matching[0]
    if "*" in imp.names or t not in imp.names:
        return None
    idx = list(imp.names).index(t)
    source_name = imp.source_names[idx] if idx < len(imp.source_names) else t
    target = mapper(imp.module)
    if target is None:
        return None
    found = set(target_ids(target, source_name))
    return next(iter(found)) if len(found) == 1 else None


def _graph_analysis_for(
    store: GraphStore,
    file: str,
    lang: str,
    digest: str,
    pack_registry: PackRegistry | None,
) -> Analysis | None:
    pack = get_pack(lang, pack_registry)
    if pack is None:
        return None
    source = source_for_file(store, file, digest)
    if source is None:
        return None
    return analyze_cached(pack, file, source)


def resolve_ref(
    store: GraphStore,
    file: str,
    ref: ExtractedRef,
    pack_registry: PackRegistry | None = None,
) -> int | None:
    """Graph-backed conservative resolution of one ``ExtractedRef``."""
    with store.lock:
        if ref.kind not in RESOLVABLE_REF_KINDS:
            return None
        t = ref.target_name
        if not t or "." in t:
            return None
        meta = file_meta_map(store).get(file)
        if meta is None:
            return None
        lang, digest = meta
        pack = get_pack(lang, pack_registry)
        if pack is None:
            return None
        analysis = _graph_analysis_for(store, file, lang, digest, pack_registry)
        if analysis is None:
            return None
        syms = defs_map(store).get(file, [])

        def plain_ids(f: str, name: str) -> list[int]:
            return [sid for sid, np in defs_map(store).get(f, []) if np == name]

        def analysis_for(f: str) -> Analysis | None:
            m = file_meta_map(store).get(f)
            if m is None or m[0] != pack.language_id:
                return None
            return _graph_analysis_for(store, f, m[0], m[1], pack_registry)

        def target_ids(f: str, name: str) -> Sequence[int]:
            return pack.target_ids(
                f, name, plain_ids, analysis_for, lambda m: graph_mapped_module(store, pack, f, m)
            )

        snap = current_snapshot(store)
        if snap is not None:
            with snap.lock:
                vcache = snap.memo.setdefault("vcache", {})
        else:
            if store._vcache is None:
                store._vcache = {}
            vcache = store._vcache
        return resolve_core(
            ref,
            analysis,
            syms,
            lambda m: graph_mapped_module(store, pack, file, m),
            target_ids,
            vcache,
        )


def analysis_key(lang: str, file: str, digest: str) -> tuple[str, str, str]:
    return (lang, grammar_suffix(file), digest)


class MapResolver:
    """In-memory resolver for the cold bulk index path (identical rules)."""

    def __init__(
        self,
        file_meta: dict[str, tuple[str, str]],
        file_symbols: dict[str, list[tuple[int, str]]],
        analyses: dict[tuple[str, str, str], Analysis],
        module_paths: dict[str, dict[str, set[str]]] | None = None,
        pack_registry: PackRegistry | None = None,
    ) -> None:
        self.file_meta = file_meta
        self.file_symbols = file_symbols
        self.analyses = analyses
        self.file_paths = set(file_meta)
        self.module_paths = module_paths or {}
        self.pack_registry = pack_registry
        self._by_name: dict[tuple[str, str], list[int]] = {}
        for f, syms in file_symbols.items():
            for sid, np in syms:
                self._by_name.setdefault((f, np), []).append(sid)
        self._vcache: dict[int, Any] = {}
        self._map_memo: dict[tuple[str, str], str | None] = {}

    def map_module(self, file: str, module: str) -> str | None:
        key = (file, module)
        if key in self._map_memo:
            return self._map_memo[key]
        meta = self.file_meta.get(file)
        pack = get_pack(meta[0], self.pack_registry) if meta is not None else None
        val = (
            None
            if pack is None
            else _mapped_module(
                pack,
                file,
                module,
                self.file_paths.__contains__,
                self.module_paths.get(pack.language_id),
            )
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
        pack = get_pack(lang, self.pack_registry)
        if pack is None:
            return None
        analysis = self.analyses.get(analysis_key(lang, file, digest))
        if analysis is None:
            return None
        syms = self.file_symbols.get(file, [])

        def plain_ids(f: str, name: str) -> list[int]:
            return self._by_name.get((f, name), [])

        def analysis_for(f: str) -> Analysis | None:
            m = self.file_meta.get(f)
            if m is None or m[0] != pack.language_id:
                return None
            return self.analyses.get(analysis_key(m[0], f, m[1]))

        def target_ids(f: str, name: str) -> Sequence[int]:
            return pack.target_ids(
                f, name, plain_ids, analysis_for, lambda m: self.map_module(f, m)
            )

        return resolve_core(
            ref,
            analysis,
            syms,
            lambda m: self.map_module(file, m),
            target_ids,
            self._vcache,
        )


def refresh_resolution(
    store: GraphStore,
    path: str,
    imports: Sequence[ExtractedImport],
    resolve: Callable[[str, ExtractedRef], int | None],
    *,
    pack_registry: PackRegistry | None = None,
    ref_rows: list[list[Any]] | None = None,
    enclosing: dict[int, str] | None = None,
    current: dict[int, int | None] | None = None,
) -> int:
    """Re-resolve stored refs for ``path`` and diff-update USES & IMPORTS edges."""
    with store.lock:
        if ref_rows is None:
            ref_rows = rows(
                store,
                "MATCH (r:Ref) WHERE r.file = $f "
                "RETURN r.id, r.target_name, r.kind, r.start_byte, r.end_byte",
                {"f": path},
            )
        if enclosing is None:
            enclosing = {}
            for rid, np in rows(
                store,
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
            if target is None and kind != EXTERNAL_REF_KIND:
                unresolved += 1
            if current is not None and current.get(rid) == target:
                continue
            flips.append((rid, target))

        mapper = imports_mapper_for(store, path, pack_registry)
        want = {t for t in (mapper(imp.module) for imp in imports) if t is not None}
        have = {
            r[0]
            for r in rows(
                store,
                "MATCH (f:File {path: $p})-[:IMPORTS]->(b:File) RETURN b.path",
                {"p": path},
            )
        }
        add, drop = want - have, have - want
        if not flips and not add and not drop:
            return unresolved

        with write_tx(store):
            conn = current_conn(store)
            for rid, target in flips:
                set_resolved(store, rid, target)
            for t in sorted(drop):
                conn.execute(
                    "MATCH (a:File {path: $p})-[e:IMPORTS]->(b:File {path: $t}) DELETE e",
                    {"p": path, "t": t},
                )
            for t in sorted(add):
                conn.execute(
                    "MATCH (a:File {path: $p}), (b:File {path: $t}) MERGE (a)-[:IMPORTS]->(b)",
                    {"p": path, "t": t},
                )
        return unresolved
