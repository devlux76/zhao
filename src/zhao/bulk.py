"""Bulk cold-index path (m1.4 §2.1): extract all -> stage CSV -> COPY -> refresh.

Used by index_repo ONLY on an EMPTY graph. The per-file transactional path
(M1.1 contract) is kept for every non-empty graph; there is no silent bulk
overwrite of stored state.

Why COPY: the per-file MERGE path is ~O(N²) on ladybug 0.22.3 (eval/b5/
results.md profile); COPY FROM CSV loads the identical 10k shape in ~1.6 s
of engine time. Ids stay the deterministic Python-side formulas
(graph.symbol_id / graph.ref_id); resolution runs through the SAME rule
engine as resolve_ref (resolve._resolve_core via resolve.MapResolver), so
the bulk graph is shape-identical to the per-file graph (gated by
eval/b5/shape_gate.py reusing query_scaling.verify).

COPY follows the bulk loader in eval/b5/query_scaling.py, with the CSV
dialect pinned to match the writer. COPY maintains the existing FTS index
(probed), so search() works afterwards.

Files that vanish between the walk snapshot and open/stat are skipped so a
concurrent deletion cannot crash a cold index run.
"""

import csv
import hashlib
import os
import tempfile
import time
from pathlib import Path

from zhao import graph, resolve
from zhao.packs import (
    EXTERNAL_REF_KIND,
    ExtractedRef,
    pack_for_path,
    parse_source,
)
from zhao.resolve_analysis import analysis_key
from zhao.resolve_attr import _external_shadowed_by_repo
from zhao.resolve_modules import _pack_for_lang, indexed_module_paths


# Match csv.excel: a comma delimiter and doubled double quotes. Ladybug's
# dialect sample can miss quoted fields later in the file (bug 41a8f6f).
_COPY_CSV_OPTIONS = """HEADER=true, AUTO_DETECT=false, DELIM=',', QUOTE='"', ESCAPE='"'"""


def _extract_all(repo: Path, rels: list[str]):
    """Parse + extract every walked file once; build the resolution maps.

    Returns (files, file_meta, file_symbols, analyses, n_symbols, n_refs).
    The binding/import analysis runs on the SAME tree as extraction (no
    second parse) and is kept for the whole bulk run, so resolution never
    reparses (m1.4 §2.1 "refresh_resolution with the analysis cache").
    String paths + os.stat/open: no per-file pathlib overhead (m1.4 §2.3).
    """
    files = []
    file_meta: dict[str, tuple[str, str]] = {}
    file_symbols: dict[str, list[tuple[int, str]]] = {}
    analyses: dict[tuple[str, str, str], tuple] = {}
    n_symbols = n_refs = 0
    repo_s = str(repo)
    for rel in rels:
        path_s = repo_s + "/" + rel
        try:
            with open(path_s, "rb") as fh:
                source = fh.read()
        except OSError:
            continue  # walk/read race: file vanished after the walk snapshot
        digest = hashlib.sha256(source).hexdigest()
        pack = pack_for_path(rel)
        tree = parse_source(pack, rel, source)
        symbols, refs, imports = pack.extract(tree, source)
        # Uniform binding/import/export analysis behind the pack contract
        # (language-abstraction.md §2) — no ``lang`` branch on the cold path.
        analyses[analysis_key(pack.language_id, rel, digest)] = pack.analyze(tree)
        try:
            st = os.stat(path_s)
        except OSError:
            continue  # vanished between open and stat; nothing staged yet
        sids = [graph.symbol_id(rel, s) for s in symbols]
        file_meta[rel] = (pack.language_id, digest)
        file_symbols[rel] = list(zip(sids, [s.name_path for s in symbols]))
        files.append(
            {
                "rel": rel,
                "lang": pack.language_id,
                "digest": digest,
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "symbols": symbols,
                "sids": sids,
                "sigs": [
                    hashlib.sha256(source[s.start_byte : s.body_start]).hexdigest()
                    for s in symbols
                ],
                "refs": refs,
                "imports": imports,
            }
        )
        n_symbols += len(symbols)
        n_refs += len(refs)
    return files, file_meta, file_symbols, analyses, n_symbols, n_refs


def _stage(files, resolver: resolve.MapResolver):
    """Resolve every ref through the shared rule engine and stage all rows."""
    file_rows, sym_rows, ref_rows = [], [], []
    defines, in_symbol, uses, imports_edges = set(), set(), set(), set()
    for f in files:
        rel = f["rel"]
        file_rows.append(
            [rel, f["lang"], f["digest"], f["mtime_ns"], f["size"], time.time_ns()]
        )
        for s, sid, sig in zip(f["symbols"], f["sids"], f["sigs"]):
            sym_rows.append(
                [sid, rel, s.name_path, s.kind, s.start_byte, s.end_byte,
                 s.body_start, s.body_end, sig, s.body_status]
            )
            defines.add((rel, sid))
        for r in f["refs"]:
            rid = graph.ref_id(rel, r)
            target = resolver.resolve(rel, r)
            ref_rows.append(
                [rid, rel, r.target_name, r.kind, r.start_byte, r.end_byte,
                 target is not None]
            )
            enc = graph.enclosing_for(f["symbols"], r)
            if enc is not None:
                for s, sid in zip(f["symbols"], f["sids"]):
                    if (
                        s.name_path == enc
                        and s.start_byte <= r.start_byte
                        and r.end_byte <= s.end_byte
                    ):
                        in_symbol.add((rid, sid))
            if target is not None:
                uses.add((rid, target))
        # IMPORTS edges use the SAME exactly-one-candidate mapper as resolution
        # (m3.md §3.1) so the cold graph matches the per-file graph (m1.4 §2.1).
        for imp in f["imports"]:
            target = resolver.map_module(rel, imp.module)
            if target is not None:
                imports_edges.add((rel, target))
    return {
        "file": file_rows,
        "symbol": sym_rows,
        "ref": ref_rows,
        "defines": sorted(defines),
        "in_symbol": sorted(in_symbol),
        "uses": sorted(uses),
        "imports": sorted(imports_edges),
    }


def _copy_load(g: graph.Graph, rows: dict) -> None:
    """Load the staged CSV rows using a fixed dialect."""
    conn = g.conn
    with tempfile.TemporaryDirectory(prefix="zhao-bulk-") as td:
        csv_dir = Path(td)

        def write_csv(name, header, data):
            p = csv_dir / f"{name}.csv"
            with open(p, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh, dialect=csv.excel)
                w.writerow(header)
                w.writerows(data)
            return p

        p = write_csv(
            "file", ["path", "lang", "sha256", "mtime_ns", "size", "indexed_at"],
            rows["file"],
        )
        conn.execute(f"COPY File FROM '{p}' ({_COPY_CSV_OPTIONS})")
        p = write_csv(
            "symbol",
            ["id", "file", "name_path", "kind", "start_byte", "end_byte",
             "body_start", "body_end", "sig_hash", "body_status"],
            rows["symbol"],
        )
        conn.execute(f"COPY Symbol FROM '{p}' ({_COPY_CSV_OPTIONS})")
        p = write_csv(
            "ref",
            ["id", "file", "target_name", "kind", "start_byte", "end_byte", "resolved"],
            ([r[:6] + ["true" if r[6] else "false"] for r in rows["ref"]]),
        )
        conn.execute(f"COPY Ref FROM '{p}' ({_COPY_CSV_OPTIONS})")
        p = write_csv("defines", ["from", "to"], rows["defines"])
        conn.execute(f"COPY DEFINES FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='File', TO='Symbol')")
        p = write_csv("in_symbol", ["from", "to"], rows["in_symbol"])
        conn.execute(f"COPY IN_SYMBOL FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='Ref', TO='Symbol')")
        p = write_csv("uses", ["from", "to"], rows["uses"])
        conn.execute(f"COPY USES FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='Ref', TO='Symbol')")
        p = write_csv("imports", ["from", "to"], rows["imports"])
        conn.execute(f"COPY IMPORTS FROM '{p}' ({_COPY_CSV_OPTIONS}, FROM='File', TO='File')")


def _bulk_refresh(g: graph.Graph, resolver: resolve.MapResolver, expected_imports) -> int:
    """Resolve ALL stored refs again after the load (m1.4 §2.1) and apply
    only diffs. Staging already resolved through the same rule engine over
    the same complete state, so this is a verification pass: reads happen in
    three single scans, writes only where the stored answer differs.
    Returns the unresolved-ref count."""
    stored = graph._rows(
        g,
        "MATCH (r:Ref) RETURN r.id, r.file, r.target_name, r.kind, "
        "r.start_byte, r.end_byte, r.resolved",
    )
    enclosing: dict[int, str] = {}
    for rid, np in graph._rows(
        g, "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) RETURN r.id, s.name_path"
    ):
        enclosing[rid] = np
    cur_uses: dict[int, set[int]] = {}
    for rid, sid in graph._rows(g, "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.id, s.id"):
        cur_uses.setdefault(rid, set()).add(sid)
    # Seed the per-file STORED-ref cache from the rows already in hand
    # (m1.4 §2.3): later incremental refreshes skip the Ref/IN_SYMBOL scans.
    rows_by_file: dict[str, list] = {}
    rid_file: dict[int, str] = {}
    for rid, file, tn, kind, sb, eb, resolved in stored:
        rows_by_file.setdefault(file, []).append([rid, tn, kind, sb, eb])
        rid_file[rid] = file
    enc_by_file: dict[str, dict] = {}
    for rid, np in enclosing.items():
        enc_by_file.setdefault(rid_file[rid], {})[rid] = np
    g._ref_cache = {
        f: (rows_by_file.get(f, []), enc_by_file.get(f, {})) for f in resolver.file_meta
    }
    unresolved = 0
    imports_by_file: dict[str, list] = {}

    def imports_for(file: str) -> list:
        if file not in imports_by_file:
            meta = resolver.file_meta.get(file)
            analysis = (
                resolver.analyses.get(analysis_key(meta[0], file, meta[1]))
                if meta is not None
                else None
            )
            imports_by_file[file] = (
                [imp for _sb, _eb, imp in analysis.import_sites]
                if analysis is not None
                else []
            )
        return imports_by_file[file]

    for rid, file, tn, kind, sb, eb, resolved in stored:
        ref = ExtractedRef(tn, kind, sb, eb, enclosing.get(rid))
        target = resolver.resolve(file, ref)
        # Repo module shadowing a stdlib name: the import binds the repo
        # symbol, so a missing target is a broken call, not external.
        relabel = target is None and _external_shadowed_by_repo(
            ref, imports_for(file), lambda m: resolver.map_module(file, m)
        )
        if relabel:
            kind = "call"
        want = {target} if target is not None else set()
        if (
            cur_uses.get(rid, set()) != want
            or resolved != (target is not None)
            or relabel
        ):
            graph.set_resolved(g, rid, target)
            if relabel:
                g.conn.execute(
                    "MATCH (r:Ref {id: $rid}) SET r.kind = 'call'", {"rid": rid}
                )
        if target is None and kind != EXTERNAL_REF_KIND:
            # bug 5f38e6d: unresolved externals are the external bucket, not
            # broken calls (bulk path — the incremental refresh agrees).
            unresolved += 1
    # IMPORTS edges were staged with the same candidate logic; verify the
    # set and repair any mismatched file through the standard machinery.
    have = {
        (a, b)
        for a, b in graph._rows(g, "MATCH (a:File)-[:IMPORTS]->(b:File) RETURN a.path, b.path")
    }
    if have != expected_imports:
        bad_files = {a for a, _ in have ^ expected_imports}
        for rel in sorted(bad_files):
            g.conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": rel})
        # re-create from the staged expectation (authoritative mapper output)
        for a, b in sorted(expected_imports):
            if a in bad_files:
                g.conn.execute(
                    "MATCH (a:File {path: $p}), (b:File {path: $t}) "
                    "MERGE (a)-[:IMPORTS]->(b)",
                    {"p": a, "t": b},
                )
    return unresolved


def bulk_index(g: graph.Graph, repo: Path, rels: list[str]):
    """Cold-index an EMPTY graph via COPY. Returns (indexed, symbols, refs,
    unresolved) for IndexReport. Caller (indexer.index_repo) guarantees the
    graph is empty; deterministic ids and resolution rules are unchanged."""
    repo = Path(repo)
    files, file_meta, file_symbols, analyses, n_symbols, n_refs = _extract_all(repo, rels)
    # bug 9fae8d0: the bulk (cold) path must consult the same indexed module
    # map the graph path builds, or the two shapes diverge (conformance
    # test_pack_bulk_equals_incremental).
    module_paths = indexed_module_paths(
        (s.name_path, f["rel"])
        for f in files
        if getattr(_pack_for_lang(f["lang"]), "uses_indexed_modules", False)
        for s in f["symbols"] if s.kind == "module"
    )
    resolver = resolve.MapResolver(file_meta, file_symbols, analyses, module_paths)
    rows = _stage(files, resolver)
    _copy_load(g, rows)
    graph.invalidate_symbol_cache(g)
    unresolved = _bulk_refresh(g, resolver, set(rows["imports"]))
    # Seed the skip-check cache from the staged records (m1.4 §2.3).
    g._file_cache = {
        f["rel"]: (f["digest"], f["mtime_ns"], f["size"]) for f in files
    }
    # Seed the resolution probe caches too (db6a7da): same rows, no scans.
    g._meta_cache = {f["rel"]: (f["lang"], f["digest"]) for f in files}
    g._defs_cache = {
        f["rel"]: list(zip(f["sids"], [s.name_path for s in f["symbols"]]))
        for f in files
    }
    g._files_gen += 1
    return len(files), n_symbols, n_refs, unresolved
