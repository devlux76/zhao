"""Incremental indexer: walk -> hash -> parse -> extract -> store (m1.md §3.4).

Single transaction per file (graph.replace_file), deterministic sorted order,
hash-based skip, removal of files absent from the walk, and a deferred
cross-file resolution pass (storage.md §5) so from-import targets indexed
later in the sorted order still resolve.

m1.4 write-path changes:
- EMPTY graph ⇒ bulk cold path (zhao.bulk: extract all, COPY FROM CSV,
  resolve all refs). Non-empty graph ⇒ the per-file transactional path
  below, unchanged semantics (no silent bulk overwrite).
- Incremental indexing and stale_files both compare content hashes. Matching
  mtime and size can hide a content change, so neither can authorize a skip.
- walk_repo's non-git branch uses os.scandir (same file set/order as the
  former os.walk implementation, ~40× cheaper at 10k); the extension filter
  replicates pack_for_path's pathlib-suffix decision exactly.
- M3.1 freshness: an ADD/REMOVE changes the File set the exactly-one module
  mapper consults, so all skipped files' refs are re-resolved on such runs
  (a new shadowing file can invalidate a previously RESOLVED importer).
  Single-file edits keep the narrow unresolved-only refresh. Files that
  vanish between the walk snapshot and a read are skipped, never fatal.
"""

import hashlib
import os
import stat as stat_mod
import subprocess
from dataclasses import dataclass
from pathlib import Path

from zhao import bulk
from zhao.graph import (
    Graph,
    _rows,
    enclosing_for,
    file_map,
    ref_id,
    refresh_resolution,
    remove_file,
    replace_file,
    resolve_ref,
)
from zhao.packs import (
    EXTERNAL_REF_KIND,
    extract_cached,
    pack_for_path,
    parse_source,
    supported_extensions,
)
from zhao.resolve_modules import defined_modules, modules_by_file

_EXCLUDE_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", "dist", "build"}

# bca96ab: one-time repair marker for stores written before re-resolution
# replaced USES edges. Absent ⇒ ONE in-engine duplicate scan (and a refresh
# of the affected files); stamped after a successful index, so fresh stores
# and every later warm no-op run stay scan-free.
_USES_SINGLE_EDGE_MARKER = "uses_single_edge"

# 71cadd9: one-time repair marker for stores written before the analysis cache
# was keyed by (lang, SUFFIX, digest). The old key let a byte-identical
# .ts/.tsx pair share one analysis, so stored TS refs can be unresolved or
# wrong. Absent ⇒ ONE re-resolution of the stored TypeScript ref population,
# stamped only after success; fresh stores are stamped directly.
_TS_ANALYSIS_MARKER = "ts_suffix_analysis"
_TS_ANALYSIS_VERSION = "1"


@dataclass(frozen=True)
class IndexReport:
    indexed: int
    skipped: int
    removed: int
    symbols: int  # entities WRITTEN THIS RUN (0 on a fully-skipped run)
    refs: int
    unresolved: int


def _uses_single_edge_stamped(g) -> bool:
    """Has this store already completed the bca96ab legacy repair pass?"""
    return bool(
        _rows(
            g,
            "MATCH (m:Meta {k: $k}) RETURN m.v",
            {"k": _USES_SINGLE_EDGE_MARKER},
        )
    )


def _duplicate_uses_files(g) -> list[str]:
    """Files holding a ref with MORE than one USES edge (in-engine grouping).

    Only called on an UNSTAMPED store: the pre-fix refresh MERGEd a new edge
    without deleting the old one. The engine groups, so Python materializes
    one row per affected file, not every USES edge.
    """
    return [
        r[0]
        for r in _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WITH r, count(s) AS n "
            "WHERE n > 1 RETURN DISTINCT r.file",
        )
    ]


def _mark_uses_single_edge(g) -> None:
    """Record a successful repair pass; a raised refresh leaves it unset."""
    if _uses_single_edge_stamped(g):
        return
    g.conn.execute(
        "CREATE (m:Meta {k: $k, v: $v})",
        {"k": _USES_SINGLE_EDGE_MARKER, "v": "1"},
    )


def _ts_analysis_stamped(g) -> bool:
    """Has this store completed the 71cadd9 legacy TypeScript repair pass?"""
    return bool(
        _rows(
            g,
            "MATCH (m:Meta {k: $k}) WHERE m.v = $v RETURN m.v",
            {"k": _TS_ANALYSIS_MARKER, "v": _TS_ANALYSIS_VERSION},
        )
    )


def _ts_legacy_files(g, stored: dict) -> list[str]:
    """Stored files whose language opts into the 71cadd9 legacy analysis repair.

    The old analysis key could leave a ref unresolved OR resolved against the
    wrong symbol, so BOTH resolved and unresolved refs are re-resolved. The
    pack-owned marker keeps the selection out of core language-name branches;
    ``stored`` restricts the scan to the current File set, and only opted-in
    packs' files enter the result, so no other pack's ref is re-resolved.
    """
    opted_in = {
        rel
        for rel in stored
        if (pack := pack_for_path(rel)) is not None
        and getattr(pack, "legacy_analysis_suffix_repair", False)
    }
    if not opted_in:
        return []
    return [
        r[0]
        for r in _rows(
            g,
            "MATCH (r:Ref) WHERE r.file IN $fs RETURN DISTINCT r.file",
            {"fs": sorted(opted_in)},
        )
    ]


def _mark_ts_analysis(g) -> None:
    """Version-stamp a successful 71cadd9 repair; failure leaves it unset."""
    g.conn.execute(
        "MERGE (m:Meta {k: $k}) SET m.v = $v",
        {"k": _TS_ANALYSIS_MARKER, "v": _TS_ANALYSIS_VERSION},
    )


def _has_pack_suffix(rel: str, exts: frozenset[str]) -> bool:
    """Exact replica of pack_for_path's decision without constructing a Path:
    pathlib's suffix is name[rfind('.'):] iff 0 < i < len(name)-1, lowercased."""
    base = rel.rsplit("/", 1)[-1]
    i = base.rfind(".")
    return 0 < i < len(base) - 1 and base[i:].lower() in exts


def _walk_stats(repo: Path) -> list[tuple[str, int, int]]:
    """(rel posix path, mtime_ns, size) for pack-supported files that EXIST
    on disk, sorted by path (m1.md §3.4 semantics, m1.4 §2.3 hot path).

    git ls-files when .git is present: tracked plus untracked-not-ignored
    files (a new file is indexed before it is staged); else an os.scandir traversal with default build-artifact excludes
    (same file set/order as the former os.walk implementation). ONE stat per
    file: the existence check and stored metadata come from the
    same syscall (DirEntry caches it), and no Path objects are built per
    file — pathlib overhead dominated the 10k incremental profile.
    """
    repo_s = str(repo)
    exts = supported_extensions()
    out: list[tuple[str, int, int]] = []
    if (repo / ".git").exists():
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=repo, capture_output=True, check=True)
        rels = [r for r in proc.stdout.decode("utf-8", "replace").split("\0") if r]
        for rel in sorted(set(rels)):
            if not _has_pack_suffix(rel, exts):
                continue
            try:
                st = os.stat(repo_s + "/" + rel)
            except OSError:
                continue  # git-tracked-but-deleted ⇒ absent
            if stat_mod.S_ISREG(st.st_mode):
                out.append((rel, st.st_mtime_ns, st.st_size))
        return out
    prefix = len(repo_s) + 1
    stack = [repo_s]
    while stack:
        d = stack.pop()
        with os.scandir(d) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    if e.name not in _EXCLUDE_DIRS and not e.name.endswith(".egg-info"):
                        stack.append(e.path)
                elif _has_pack_suffix(e.name, exts) and e.is_file():
                    try:
                        st = e.stat()  # cached from is_file(); follows symlinks
                    except OSError:
                        continue  # vanished between scandir and stat (race)
                    out.append(
                        (e.path[prefix:].replace(os.sep, "/"), st.st_mtime_ns, st.st_size)
                    )
    out.sort()
    return out


def walk_repo(repo: Path) -> list[Path]:
    """Pack-supported files that EXIST on disk, sorted (m1.md §3.4)."""
    repo = Path(repo)
    return [repo / rel for rel, _, _ in _walk_stats(repo)]


def index_repo(repo: Path, g: Graph) -> IndexReport:
    """Index a repo into g (m1.md §3.4, m1.4 §2.1).

    EMPTY graph ⇒ bulk COPY cold path. Any stored state ⇒ the per-file
    transactional path with content hash skip.
    """
    repo = Path(repo)
    g.root = repo
    walked = _walk_stats(repo)
    stored = file_map(g)
    if (
        not stored
        and not _rows(g, "MATCH (s:Symbol) RETURN count(s)")[0][0]
        and not _rows(g, "MATCH (r:Ref) RETURN count(r)")[0][0]
    ):
        rels = [rel for rel, _, _ in walked]
        indexed, n_symbols, n_refs, unresolved = bulk.bulk_index(g, repo, rels)
        _mark_uses_single_edge(g)  # cold path: no pre-fix edges can exist
        _mark_ts_analysis(g)  # cold path: suffix-keyed analysis already ran
        return IndexReport(indexed, 0, 0, n_symbols, n_refs, unresolved)
    return _index_per_file(repo, g, walked, stored)


def _index_per_file(
    repo: Path, g: Graph, walked: list[tuple[str, int, int]], stored: dict
) -> IndexReport:
    """The M1.1 per-file transactional path (kept for non-empty graphs).
    walked carries (rel, mtime_ns, size) from the single-stat walk; stored
    is the (cached) path -> (sha256, mtime_ns, size) map."""
    g.root = repo
    # file_map returns the LIVE cache dict (replace_file/remove_file mutate it),
    # so snapshot the pre-run file set before any writes for ADD/REMOVE detection.
    original_paths = set(stored)

    indexed = skipped = removed = n_symbols = n_refs = 0
    written: list[tuple[str, list]] = []  # (rel, imports) for the deferred pass
    written_data: dict[str, tuple] = {}  # rel -> (symbols, refs, targets)
    vanished: set[str] = set()  # walked but gone before read (walk/read race)
    # bug 9fae8d0: indexed-module packs map a module to the file whose index
    # holds the defmodule, so an edit that changes a file's MODULE SET can
    # re-target (or make ambiguous) calls in files that were not written.
    # Pre-run membership is read lazily, once, on the first such write.
    old_modules: dict[str, set[str]] | None = None
    membership_changed = False
    for rel, mt, _size in walked:
        rec = stored.get(rel)
        p = repo / rel
        try:
            source = p.read_bytes()
        except OSError:
            # Walk/read race: the file vanished after the walk snapshot.
            # Skip it; if it was stored, count it as removed below.
            vanished.add(rel)
            continue
        digest = hashlib.sha256(source).hexdigest()
        if rec is not None and rec[0] == digest:
            skipped += 1
            continue
        pack = pack_for_path(rel)
        tree = parse_source(pack, rel, source)
        symbols, refs, imports = pack.extract(tree, source)
        if not membership_changed and getattr(pack, "uses_indexed_modules", False):
            if old_modules is None:
                old_modules = modules_by_file(g, pack.language_id)
            if defined_modules(pack, symbols) != old_modules.get(rel, set()):
                membership_changed = True
        # Record replace_file's resolution answers so the deferred refresh
        # can skip refs whose answer is unchanged (diff-only writes).
        targets: dict[int, int | None] = {}

        def _resolve_record(file, ref, _g=g, _t=targets):
            t = resolve_ref(_g, file, ref)
            _t[ref_id(file, ref)] = t
            return t

        replace_file(
            g,
            rel,
            pack.language_id,
            digest,
            mt,
            symbols,
            refs,
            imports,
            _resolve_record,
        )
        indexed += 1
        n_symbols += len(symbols)
        n_refs += len(refs)
        written.append((rel, imports))
        written_data[rel] = (symbols, refs, targets)

    # Capture importers of removed targets BEFORE removal: DETACH DELETE
    # takes the incoming IMPORTS edges with it, so afterwards the graph no
    # longer records who depended on the removed file (m1.md §3.4).
    removed_rels = sorted(original_paths - {rel for rel, _, _ in walked} - vanished)
    doomed_importers: set[str] = set()
    if removed_rels:
        for (a,) in _rows(
            g,
            "MATCH (a:File)-[:IMPORTS]->(b:File) WHERE b.path IN $ps "
            "RETURN DISTINCT a.path",
            {"ps": removed_rels},
        ):
            doomed_importers.add(a)
    for rel in removed_rels:
        remove_file(g, rel)
        removed += 1

    # Deferred cross-file resolution: targets indexed later are now present.
    # Written files: the ref rows just stored are exactly the extraction
    # (replace_file inserted them with these ids), so pass them directly and
    # skip the per-file Ref/IN_SYMBOL scans (m1.4 §2.3). Enclosing scopes use
    # the same range-containment match replace_file applied. Refs whose
    # answer equals replace_file's are not rewritten (diff-only).
    unresolved = 0
    for rel, imports in written:
        symbols, refs, targets = written_data[rel]
        rrows = [
            [ref_id(rel, r), r.target_name, r.kind, r.start_byte, r.end_byte]
            for r in refs
        ]
        enc = {ref_id(rel, r): enclosing_for(symbols, r) for r in refs}
        enc = {rid: np for rid, np in enc.items() if np is not None}
        unresolved += refresh_resolution(
            g, rel, imports, lambda file, ref: resolve_ref(g, file, ref),
            ref_rows=rrows, enclosing=enc, current=targets,
        )

    # Resolution freshness (m1.md §3.4): skipped files whose IMPORTS targets
    # were written or removed this run had their USES edges detached (flags
    # already reset by replace_file/remove_file); re-run resolution so they
    # are either correctly re-resolved or honestly unresolved. Written files
    # were refreshed above; removed files no longer exist.
    written_rels = {rel for rel, _ in written}
    affected = set(doomed_importers)
    if written_rels:
        for (a,) in _rows(
            g,
            "MATCH (a:File)-[:IMPORTS]->(b:File) WHERE b.path IN $ps "
            "RETURN DISTINCT a.path",
            {"ps": sorted(written_rels)},
        ):
            affected.add(a)
    # Added/removed-file refresh (m1.2.md §5b.2, m3.md §3.1 freshness): a
    # newly ADDED file has no IMPORTS edge from a skipped importer yet, and a
    # shadowing ADD can make a RESOLVED import ambiguous (two candidates ⇒
    # exactly-one rule refuses). The edge-based selection above sees neither.
    # On any ADD/REMOVE, refresh ALL skipped files with refs, resolved or not
    # (m1.2.md §5 simplest-correct full refresh); the module→file mapping is
    # always derived from the CURRENT File set. A pure EDIT keeps the narrower
    # unresolved-only selection, so the single-file path stays incremental.
    added_rels = written_rels - original_paths
    if added_rels or removed_rels or membership_changed:
        for (a,) in _rows(g, "MATCH (r:Ref) RETURN DISTINCT r.file"):
            affected.add(a)
    elif written_rels:
        # bug 5f38e6d: unresolved external refs need no re-resolution — the
        # IMPORTS-edge selection above still covers the repo-collision case
        # (external remote sites carry their module import edge).
        for (a,) in _rows(
            g,
            "MATCH (r:Ref) WHERE r.resolved = false AND r.kind <> $ext "
            "RETURN DISTINCT r.file",
            {"ext": EXTERNAL_REF_KIND},
        ):
            affected.add(a)
    # bca96ab: a pre-fix store can hold a ref with TWO USES edges. Detect
    # those files ONCE (in-engine grouping) only while this store has not
    # completed the repair pass: normal activation/reindex then heals a
    # persisted store without a source edit, while fresh and already-stamped
    # stores pay nothing on a warm no-op. The conditional seed scan below
    # turns a multi-edge ref into its full sid list, forcing set_resolved to
    # replace the stale edge.
    legacy_unstamped = not _uses_single_edge_stamped(g)
    if legacy_unstamped:
        affected.update(_duplicate_uses_files(g))
    # 71cadd9: pre-suffix-key stores may hold TS refs resolved against the
    # wrong analysis (or left unresolved). Re-resolve every stored TS ref
    # file ONCE, on the normal activation/reindex path, with no source edit.
    ts_unstamped = not _ts_analysis_stamped(g)
    if ts_unstamped:
        affected.update(_ts_legacy_files(g, stored))
    affected -= written_rels
    affected -= set(removed_rels)
    affected_files = [rel for rel in sorted(affected) if (repo / rel).is_file()]
    if affected_files:
        # STORED ref rows come from the per-file cache when present (m1.4
        # §2.3); only cache-missing files are batch-read (one pair of scans
        # for ALL of them, instead of two scans per file).
        if g._ref_cache is None:
            g._ref_cache = {}
        missing = [rel for rel in affected_files if rel not in g._ref_cache]
        if missing:
            by_file: dict[str, list] = {rel: [] for rel in missing}
            for rid, f, tn, kind, sb, eb in _rows(
                g,
                "MATCH (r:Ref) WHERE r.file IN $fs "
                "RETURN r.id, r.file, r.target_name, r.kind, r.start_byte, r.end_byte",
                {"fs": missing},
            ):
                by_file[f].append([rid, tn, kind, sb, eb])
            enc_by_file: dict[str, dict] = {rel: {} for rel in missing}
            rid_file = {row[0]: f for f, rows_ in by_file.items() for row in rows_}
            for rid, np in _rows(
                g,
                "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) WHERE r.file IN $fs "
                "RETURN r.id, s.name_path",
                {"fs": missing},
            ):
                f = rid_file.get(rid)
                if f is not None:
                    enc_by_file[f][rid] = np
            for rel in missing:
                g._ref_cache[rel] = (by_file[rel], enc_by_file[rel])
        # Diff-only importer refresh: a skipped file's ref whose USES edge
        # survived points into a file NOT written this run (written files'
        # symbols were all detached), so its resolution is unchanged. db6a7da:
        # ONE resolved-USES scan seeds every affected file's current map (the
        # former one-point-query-per-ref loop was the dominant cost on wide
        # edits) and passes it as ``current`` so refresh_resolution skips the
        # redundant idempotent rewrites; only refs whose edge was detached
        # (target file written/removed) are rewritten. Every ref is still
        # re-resolved, so the final state is identical. bca96ab: a ref with
        # MORE than one USES edge (stale MERGE-left edge in a pre-fix store)
        # seeds its full sid list instead — a list never equals an int/None
        # target, so the ref always flips and set_resolved heals it to one.
        current: dict[str, dict] = {rel: {} for rel in affected_files}
        want = {rel: {row[0] for row in g._ref_cache[rel][0]} for rel in affected_files}
        cur_sets: dict[tuple[str, int], list] = {}
        for f, rid, sid in _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.resolved = true "
            "RETURN r.file, r.id, s.id",
        ):
            w = want.get(f)
            if w is not None and rid in w:
                cur_sets.setdefault((f, rid), []).append(sid)
        for (f, rid), sids in cur_sets.items():
            current[f][rid] = sids[0] if len(sids) == 1 else sids
        for rel in affected_files:
            rrows, enc = g._ref_cache[rel]
            pack = pack_for_path(rel)
            try:
                source = (repo / rel).read_bytes()  # reparse for current imports
            except OSError:
                continue  # vanished after the walk; next run removes it
            # db6a7da: extract_cached = parse tree + extraction memoized by
            # content hash; unchanged files cost a hash, not a tree walk.
            _, _, imports = extract_cached(pack, rel, source)
            refresh_resolution(
                g, rel, imports, lambda file, ref: resolve_ref(g, file, ref),
                ref_rows=rrows, enclosing=enc, current=current[rel],
            )

    if legacy_unstamped:
        _mark_uses_single_edge(g)  # repair pass landed; no rescan next time
    if ts_unstamped:
        _mark_ts_analysis(g)  # TS re-resolution landed; warm runs skip the scan
    return IndexReport(indexed, skipped, removed, n_symbols, n_refs, unresolved)


def stale_files(repo: Path, g: Graph) -> list[str]:
    """I6 freshness signal: stored files missing on disk or hash-mismatched."""
    repo = Path(repo)
    out: list[str] = []
    for path, digest in _rows(g, "MATCH (f:File) RETURN f.path, f.sha256"):
        p = repo / path
        if not p.is_file():
            out.append(path)
            continue
        if hashlib.sha256(p.read_bytes()).hexdigest() != digest:
            out.append(path)
    return sorted(out)
