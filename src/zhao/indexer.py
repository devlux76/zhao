"""Gitignore-respecting tracked+untracked indexer, cold bulk load, and targeted index_paths.

Strict downward dependencies: Python stdlib, ``zhao.paths``, ``zhao.plugins``,
``zhao.resolver``, ``zhao.sdk``, and ``zhao.store``.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import secrets
import stat as stat_mod
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from zhao import fsio
from zhao.graphdeps import repair_imports, reverse_importers
from zhao.paths import canonical_root, contains
from zhao.plugins import (
    PackRegistry,
    get_pack,
    pack_for_path,
    registry as default_registry,
    supported_extensions,
)
from zhao.resolver import (
    MapResolver,
    analysis_key,
    defined_modules,
    imports_mapper_for,
    indexed_module_paths,
    modules_by_file,
    refresh_resolution,
    resolve_ref,
)
from zhao.sdk import EXTERNAL_REF_KIND, ExtractedRef
from zhao.store import (
    GraphStore,
    analyze_cached,
    current_conn,
    enclosing_for,
    extract_cached,
    file_map,
    mark_pack_resolved,
    parse_cached,
    publish_snapshot,
    ref_id,
    remove_file,
    replace_file,
    rows,
    set_resolved,
    symbol_id,
    symbol_signature,
    sync_pack_stamps,
    write_tx,
)

_EXCLUDE_DIRS = frozenset(
    {".git", "__pycache__", ".venv", "venv", "node_modules", "dist", "build"}
)
_COPY_CSV_OPTIONS = """HEADER=true, AUTO_DETECT=false, DELIM=',', QUOTE='"', ESCAPE='"'"""


@dataclass(frozen=True)
class IndexReport:
    indexed: int
    skipped: int
    removed: int
    symbols: int
    refs: int
    unresolved: int


def _has_pack_suffix(rel: str, exts: frozenset[str]) -> bool:
    base = rel.rsplit("/", 1)[-1]
    idx = base.rfind(".")
    return 0 < idx < len(base) - 1 and base[idx:].lower() in exts


def walk_repo_stats(
    repo_root: str | Path,
    pack_registry: PackRegistry | None = None,
) -> list[tuple[str, int, int]]:
    """Return sorted ``(rel_posix, mtime_ns, size)`` for tracked + untracked files.

    In Git worktrees, ``git ls-files --cached --others --exclude-standard -z``
    discovers both tracked and untracked non-ignored files without requiring
    ``git add``. Outside Git, ``os.scandir`` walks regular files while skipping
    standard build/venv directories. Symlink escapes outside ``repo_root`` are
    always excluded.
    """
    exts = supported_extensions(pack_registry)
    if not exts:
        return []
    root = canonical_root(repo_root)
    root_s = str(root)
    out: list[tuple[str, int, int]] = []

    if (root / ".git").exists():
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            cwd=root,
            capture_output=True,
            check=True,
        )
        rels = sorted(
            {r for r in proc.stdout.decode("utf-8", "replace").split("\0") if r}
        )
        for rel in rels:
            if not _has_pack_suffix(rel, exts) or not contains(root, rel):
                continue
            try:
                st = os.stat(root_s + "/" + rel)
            except OSError:
                continue
            if stat_mod.S_ISREG(st.st_mode):
                out.append((rel, st.st_mtime_ns, st.st_size))
        return out

    prefix = len(root_s) + 1
    stack = [root_s]
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as it:
            for entry in it:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in _EXCLUDE_DIRS and not entry.name.endswith(".egg-info"):
                        stack.append(entry.path)
                elif _has_pack_suffix(entry.name, exts) and entry.is_file():
                    rel = entry.path[prefix:].replace(os.sep, "/")
                    if not contains(root, rel):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    if stat_mod.S_ISREG(st.st_mode):
                        out.append((rel, st.st_mtime_ns, st.st_size))
    out.sort()
    return out


# --- Cold bulk COPY path ---------------------------------------------------


def _bulk_index(
    store: GraphStore,
    root: Path,
    rels: list[str],
    reg: PackRegistry,
) -> tuple[int, int, int, int]:
    files: list[dict[str, Any]] = []
    file_meta: dict[str, tuple[str, str]] = {}
    file_symbols: dict[str, list[tuple[int, str]]] = {}
    analyses: dict[tuple[str, str, str], Any] = {}
    mod_rows_by_lang: dict[str, list[tuple[str, str]]] = {}
    n_symbols = n_refs = 0
    root_s = str(root)

    for rel in rels:
        pack = pack_for_path(rel, reg)
        if pack is None:
            continue
        path_s = root_s + "/" + rel
        try:
            with open(path_s, "rb") as fh:
                source = fh.read()
            st = os.stat(path_s)
        except OSError:
            continue
        digest = hashlib.sha256(source).hexdigest()
        parse_cached(pack, rel, source)
        extraction = extract_cached(pack, rel, source)
        analyses[analysis_key(pack.language_id, rel, digest)] = analyze_cached(
            pack, rel, source
        )
        sids = [symbol_id(rel, s) for s in extraction.symbols]
        file_meta[rel] = (pack.language_id, digest)
        file_symbols[rel] = list(
            zip(sids, [s.name_path for s in extraction.symbols])
        )
        if pack.uses_indexed_modules:
            for s in extraction.symbols:
                if s.kind == "module":
                    mod_rows_by_lang.setdefault(pack.language_id, []).append(
                        (s.name_path, rel)
                    )
        files.append(
            {
                "rel": rel,
                "lang": pack.language_id,
                "digest": digest,
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "symbols": extraction.symbols,
                "sids": sids,
                "sigs": [
                    hashlib.sha256(source[s.start_byte : s.body_start]).hexdigest()
                    for s in extraction.symbols
                ],
                "hdrs": [
                    symbol_signature(source, s) for s in extraction.symbols
                ],
                "refs": extraction.refs,
                "imports": extraction.imports,
            }
        )
        n_symbols += len(extraction.symbols)
        n_refs += len(extraction.refs)

    if not files:
        store._file_cache = {}
        store._meta_cache = {}
        store._defs_cache = {}
        return 0, 0, 0, 0

    module_paths = {
        lang: indexed_module_paths(pairs)
        for lang, pairs in mod_rows_by_lang.items()
    }
    resolver = MapResolver(file_meta, file_symbols, analyses, module_paths, reg)

    file_rows, sym_rows, ref_rows = [], [], []
    defines, in_symbol, uses, imports_edges = set(), set(), set(), set()
    unresolved = 0
    ref_cache: dict[str, tuple[list[list[Any]], dict[int, str]]] = {}

    for f in files:
        rel = f["rel"]
        file_rows.append(
            [
                rel, f["lang"], f["digest"], f["mtime_ns"], f["size"], time.time_ns(),
                json.dumps([imp.module for imp in f["imports"]]),
            ]
        )
        for s, sid, sig, hdr in zip(f["symbols"], f["sids"], f["sigs"], f["hdrs"]):
            sym_rows.append(
                [
                    sid, rel, s.name_path, s.kind, s.start_byte, s.end_byte,
                    s.body_start, s.body_end, sig, s.body_status, hdr,
                ]
            )
            defines.add((rel, sid))
        f_refs: list[list[Any]] = []
        f_enc: dict[int, str] = {}
        for r in f["refs"]:
            rid = ref_id(rel, r)
            target = resolver.resolve(rel, r)
            if target is None and r.kind != EXTERNAL_REF_KIND:
                unresolved += 1
            ref_rows.append(
                [
                    rid, rel, r.target_name, r.kind, r.start_byte, r.end_byte,
                    "true" if target is not None else "false",
                ]
            )
            f_refs.append([rid, r.target_name, r.kind, r.start_byte, r.end_byte])
            enc = enclosing_for(f["symbols"], r)
            if enc is not None:
                f_enc[rid] = enc
                for s, sid in zip(f["symbols"], f["sids"]):
                    if (
                        s.name_path == enc
                        and s.start_byte <= r.start_byte
                        and r.end_byte <= s.end_byte
                    ):
                        in_symbol.add((rid, sid))
            if target is not None:
                uses.add((rid, target))
        ref_cache[rel] = (f_refs, f_enc)
        for imp in f["imports"]:
            target_file = resolver.map_module(rel, imp.module)
            if target_file is not None:
                imports_edges.add((rel, target_file))

    conn = current_conn(store)
    with tempfile.TemporaryDirectory(prefix="zhao-bulk-") as td:
        csv_dir = Path(td)

        def write_csv(name: str, header: list[str], data: Iterable[Sequence[Any]]) -> Path:
            p = csv_dir / f"{name}.csv"
            with open(p, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh, dialect=csv.excel)
                writer.writerow(header)
                writer.writerows(data)
            return p

        p = write_csv(
            "file",
            ["path", "lang", "sha256", "mtime_ns", "size", "indexed_at", "imports_json"],
            file_rows,
        )
        conn.execute(f"COPY File FROM '{p}' ({_COPY_CSV_OPTIONS})")
        p = write_csv(
            "symbol",
            [
                "id", "file", "name_path", "kind", "start_byte", "end_byte",
                "body_start", "body_end", "sig_hash", "body_status", "signature",
            ],
            sym_rows,
        )
        conn.execute(f"COPY Symbol FROM '{p}' ({_COPY_CSV_OPTIONS})")
        p = write_csv(
            "ref",
            ["id", "file", "target_name", "kind", "start_byte", "end_byte", "resolved"],
            ref_rows,
        )
        conn.execute(f"COPY Ref FROM '{p}' ({_COPY_CSV_OPTIONS})")
        p = write_csv("defines", ["from", "to"], sorted(defines))
        conn.execute(f"COPY DEFINES FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='File', TO='Symbol')")
        p = write_csv("in_symbol", ["from", "to"], sorted(in_symbol))
        conn.execute(f"COPY IN_SYMBOL FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='Ref', TO='Symbol')")
        p = write_csv("uses", ["from", "to"], sorted(uses))
        conn.execute(f"COPY USES FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='Ref', TO='Symbol')")
        p = write_csv("imports", ["from", "to"], sorted(imports_edges))
        conn.execute(f"COPY IMPORTS FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='File', TO='File')")

    store._file_cache = {f["rel"]: (f["digest"], f["mtime_ns"], f["size"]) for f in files}
    store._meta_cache = {f["rel"]: (f["lang"], f["digest"]) for f in files}
    store._defs_cache = {
        f["rel"]: list(zip(f["sids"], [s.name_path for s in f["symbols"]])) for f in files
    }
    store._ref_cache = ref_cache
    store._files_gen += 1
    return len(files), n_symbols, n_refs, unresolved


# --- Incremental & targeted re-indexing ------------------------------------


def _refresh_stored_files(
    store: GraphStore,
    target_files: set[str],
    reg: PackRegistry,
) -> None:
    if not target_files:
        return
    flist = sorted(target_files)
    ref_rows = rows(
        store,
        "MATCH (r:Ref) WHERE r.file IN $fs "
        "RETURN r.file, r.id, r.target_name, r.kind, r.start_byte, r.end_byte",
        {"fs": flist},
    )
    enclosing: dict[int, str] = {}
    for rid, np in rows(
        store,
        "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) WHERE r.file IN $fs RETURN r.id, s.name_path",
        {"fs": flist},
    ):
        enclosing[rid] = np
    current: dict[int, int | None] = {r[1]: None for r in ref_rows}
    for rid, sid in rows(
        store,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.file IN $fs RETURN r.id, s.id",
        {"fs": flist},
    ):
        current[rid] = sid

    flips: list[tuple[int, int | None]] = []
    for f, rid, tn, kind, sb, eb in ref_rows:
        ref = ExtractedRef(tn, kind, sb, eb, enclosing.get(rid))
        target = resolve_ref(store, f, ref, reg)
        if current.get(rid) != target:
            flips.append((rid, target))

    if flips:
        with write_tx(store):
            for rid, target in flips:
                set_resolved(store, rid, target)


def _count_unresolved(store: GraphStore) -> int:
    return int(
        rows(
            store,
            "MATCH (r:Ref) WHERE r.resolved = false AND r.kind <> $ext RETURN count(r)",
            {"ext": EXTERNAL_REF_KIND},
        )[0][0]
    )


def _apply_resolution_stamps(store: GraphStore, reg: PackRegistry) -> None:
    pending = set(store.needs_resolve_langs)
    if not pending:
        return
    for lang in sorted(pending):
        pack = get_pack(lang, reg)
        if pack is None:
            continue
        lang_files = {
            r[0]
            for r in rows(
                store, "MATCH (f:File) WHERE f.lang = $lang RETURN f.path", {"lang": lang}
            )
        }
        _refresh_stored_files(store, lang_files, reg)
        mark_pack_resolved(store, lang, pack.resolution_version)


def index_repo(
    repo_root: str | Path,
    store: GraphStore,
    *,
    pack_registry: PackRegistry | None = None,
) -> IndexReport:
    """Index ``repo_root`` into ``store`` (cold bulk on empty store, else incremental)."""
    reg = default_registry() if pack_registry is None else pack_registry
    root = canonical_root(repo_root)
    with store.writer_lock:
        store.root = root
        sync_pack_stamps(store, reg)
        walked = walk_repo_stats(root, reg)
        stored = file_map(store)
        if (
            not stored
            and rows(store, "MATCH (s:Symbol) RETURN count(s)")[0][0] == 0
            and rows(store, "MATCH (r:Ref) RETURN count(r)")[0][0] == 0
        ):
            rels = [rel for rel, _, _ in walked]
            indexed, n_sym, n_ref, unres = _bulk_index(store, root, rels, reg)
            for pack in reg.packs.values():
                mark_pack_resolved(store, pack.language_id, pack.resolution_version)
            report = IndexReport(indexed, 0, 0, n_sym, n_ref, unres)
        else:
            with write_tx(store):
                report = _index_per_file(root, store, walked, stored, reg)
        # The bulk path bypasses write_tx, so publish explicitly on every path.
        publish_snapshot(store)
        # A reindex can surface new callers that no CommitRecord describes. Retire the
        # store epoch so open transactions planned before it refuse (history_truncated)
        # instead of committing against a graph that changed under them.
        store.epoch = secrets.token_hex(8)
        return report


def _index_per_file(
    root: Path,
    store: GraphStore,
    walked: list[tuple[str, int, int]],
    stored: dict[str, tuple[str, int, int]],
    reg: PackRegistry,
) -> IndexReport:
    original_paths = set(stored)
    walk_paths = {rel for rel, _, _ in walked}
    membership_changed = walk_paths != original_paths
    removed_paths = original_paths - walk_paths
    prior_modules: dict[str, dict[str, set[str]]] = {}
    if not membership_changed:
        for pack in reg.packs.values():
            if pack.uses_indexed_modules:
                prior_modules[pack.language_id] = modules_by_file(store, pack.language_id)

    # Collect importers while the removed files' incoming edges still exist.
    importers_to_refresh = reverse_importers(store, removed_paths)

    written: list[tuple[str, tuple[Any, ...], dict[int, int | None]]] = []
    skipped = symbols_n = refs_n = 0
    root_s = str(root)

    for rel, mtime_ns, _size in walked:
        pack = pack_for_path(rel, reg)
        if pack is None:
            continue
        try:
            with open(root_s + "/" + rel, "rb") as fh:
                source = fh.read()
        except OSError:
            continue
        sha = hashlib.sha256(source).hexdigest()
        prev = stored.get(rel)
        if prev is not None and prev[0] == sha:
            skipped += 1
            continue
        extraction = extract_cached(pack, rel, source)
        if not membership_changed and pack.uses_indexed_modules:
            old_mods = prior_modules.get(pack.language_id, {}).get(rel, set())
            if defined_modules(pack, extraction.symbols) != old_mods:
                membership_changed = True
        per_ref: dict[int, int | None] = {}

        def _capture(f: str, r: ExtractedRef) -> int | None:
            ans = resolve_ref(store, f, r, reg)
            per_ref[ref_id(f, r)] = ans
            return ans

        replace_file(
            store,
            rel,
            pack.language_id,
            sha,
            mtime_ns,
            extraction.symbols,
            extraction.refs,
            extraction.imports,
            _capture,
            lambda mod, _p=rel: imports_mapper_for(store, _p, reg)(mod),
        )
        written.append((rel, extraction.imports, per_ref))
        symbols_n += len(extraction.symbols)
        refs_n += len(extraction.refs)

    removed = 0
    for stale in sorted(removed_paths):
        remove_file(store, stale)
        removed += 1

    written_set = {rel for rel, _, _ in written}
    for rel, imports, per_ref in written:
        cached = store._ref_cache.get(rel) if store._ref_cache is not None else None
        refresh_resolution(
            store,
            rel,
            imports,
            lambda f, r: resolve_ref(store, f, r, reg),
            pack_registry=reg,
            ref_rows=cached[0] if cached else None,
            enclosing=cached[1] if cached else None,
            current=per_ref,
        )

    changed_imports = repair_imports(store, reg) if membership_changed else set()
    if membership_changed:
        # Re-resolve only sources whose stored import mapping actually changed.
        extra_refresh = changed_imports & walk_paths
    else:
        extra_refresh = {
            r[0]
            for r in rows(
                store, "MATCH (r:Ref) WHERE r.resolved = false RETURN DISTINCT r.file"
            )
        } & walk_paths
    importers_to_refresh |= reverse_importers(store, written_set | removed_paths | changed_imports)
    extra_refresh |= importers_to_refresh & walk_paths
    extra_refresh -= written_set
    for rel in sorted(extra_refresh):
        pack = pack_for_path(rel, reg)
        if pack is None:
            continue
        try:
            source = fsio.contained_read(root, rel)
        except OSError:
            continue
        extraction = extract_cached(pack, rel, source)
        refresh_resolution(
            store,
            rel,
            extraction.imports,
            lambda f, r: resolve_ref(store, f, r, reg),
            pack_registry=reg,
        )

    _apply_resolution_stamps(store, reg)
    return IndexReport(
        len(written), skipped, removed, symbols_n, refs_n, _count_unresolved(store)
    )


def index_paths(
    repo_root: str | Path,
    store: GraphStore,
    paths: Iterable[str],
    *,
    pack_registry: PackRegistry | None = None,
) -> IndexReport:
    """Targeted incremental reindex for Zhao self-writes (no full-repo disk scan)."""
    reg = default_registry() if pack_registry is None else pack_registry
    root = canonical_root(repo_root)
    with write_tx(store):
        store.root = root
        sync_pack_stamps(store, reg)
        stored = file_map(store)
        rel_targets = sorted({p for p in paths if contains(root, p)})
        membership_changed = False
        importers: set[str] = set()
        removed_paths: set[str] = set()
        written: list[tuple[str, tuple[Any, ...], dict[int, int | None]]] = []
        skipped = removed = symbols_n = refs_n = 0

        for rel in rel_targets:
            pack = pack_for_path(rel, reg)
            disk_path = root / rel
            if pack is None or not disk_path.is_file():
                if rel in stored:
                    importers |= reverse_importers(store, {rel})
                    remove_file(store, rel)
                    removed_paths.add(rel)
                    removed += 1
                    membership_changed = True
                continue
            try:
                source = fsio.contained_read(root, rel)
                st = disk_path.stat()
            except OSError:
                if rel in stored:
                    importers |= reverse_importers(store, {rel})
                    remove_file(store, rel)
                    removed_paths.add(rel)
                    removed += 1
                    membership_changed = True
                continue
            sha = hashlib.sha256(source).hexdigest()
            prev = stored.get(rel)
            if prev is not None and prev[0] == sha:
                skipped += 1
                continue
            if prev is None:
                membership_changed = True
            old_mods = (
                modules_by_file(store, pack.language_id).get(rel, set())
                if pack.uses_indexed_modules and prev is not None
                else set()
            )
            extraction = extract_cached(pack, rel, source)
            if pack.uses_indexed_modules and prev is not None:
                if defined_modules(pack, extraction.symbols) != old_mods:
                    membership_changed = True
            per_ref: dict[int, int | None] = {}

            def _capture(f: str, r: ExtractedRef) -> int | None:
                ans = resolve_ref(store, f, r, reg)
                per_ref[ref_id(f, r)] = ans
                return ans

            replace_file(
                store,
                rel,
                pack.language_id,
                sha,
                st.st_mtime_ns,
                extraction.symbols,
                extraction.refs,
                extraction.imports,
                _capture,
                lambda mod, _p=rel: imports_mapper_for(store, _p, reg)(mod),
            )
            written.append((rel, extraction.imports, per_ref))
            symbols_n += len(extraction.symbols)
            refs_n += len(extraction.refs)

        written_set = {rel for rel, _, _ in written}
        for rel, imports, per_ref in written:
            cached = store._ref_cache.get(rel) if store._ref_cache is not None else None
            refresh_resolution(
                store,
                rel,
                imports,
                lambda f, r: resolve_ref(store, f, r, reg),
                pack_registry=reg,
                ref_rows=cached[0] if cached else None,
                enclosing=cached[1] if cached else None,
                current=per_ref,
            )

        changed_imports = repair_imports(store, reg) if membership_changed else set()
        importers |= reverse_importers(store, written_set | removed_paths | changed_imports)
        current_stored = set(file_map(store))
        # Re-resolve changed import mappings plus both reverse closures; never
        # blanket-refresh unrelated unresolved or already-resolved files.
        affected = (importers | changed_imports) & current_stored
        affected -= written_set
        _refresh_stored_files(store, affected, reg)
        _apply_resolution_stamps(store, reg)
        return IndexReport(
            len(written), skipped, removed, symbols_n, refs_n, _count_unresolved(store)
        )


def stale_files(
    repo_root: str | Path,
    store: GraphStore,
    *,
    pack_registry: PackRegistry | None = None,
) -> list[str]:
    """Repo-relative paths whose on-disk state differs from ``store``."""
    reg = default_registry() if pack_registry is None else pack_registry
    root = canonical_root(repo_root)
    walked = walk_repo_stats(root, reg)
    stored = file_map(store)
    walk_map = {rel: (mt, sz) for rel, mt, sz in walked}
    stale = set(stored) ^ set(walk_map)
    for rel in set(stored) & set(walk_map):
        try:
            digest = hashlib.sha256(fsio.contained_read(root, rel)).hexdigest()
        except OSError:
            stale.add(rel)
            continue
        if digest != stored[rel][0]:
            stale.add(rel)
    return sorted(stale)
