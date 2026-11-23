"""Incremental indexer: walk -> hash -> parse -> extract -> store (m1.md §3.4).

Single transaction per file (graph.replace_file), deterministic sorted order,
hash-based skip, removal of files absent from the walk, and a deferred
cross-file resolution pass (storage.md §5) so from-import targets indexed
later in the sorted order still resolve.
"""

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from glyphon.graph import Graph, _rows, refresh_resolution, remove_file, replace_file, resolve_ref
from glyphon.packs import pack_for_path, parse_source

_EXCLUDE_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", "dist", "build"}


@dataclass(frozen=True)
class IndexReport:
    indexed: int
    skipped: int
    removed: int
    symbols: int  # entities WRITTEN THIS RUN (0 on a fully-skipped run)
    refs: int
    unresolved: int


def walk_repo(repo: Path) -> list[Path]:
    """Pack-supported files that EXIST on disk, sorted (m1.md §3.4).

    git ls-files when .git is present (respects .gitignore via the tracked
    set); else os.walk with default build-artifact excludes.
    """
    repo = Path(repo)
    rels: list[str] = []
    if (repo / ".git").exists():
        proc = subprocess.run(
            ["git", "ls-files", "-z"], cwd=repo, capture_output=True, check=True
        )
        rels = [r for r in proc.stdout.decode("utf-8", "replace").split("\0") if r]
    else:
        for dirpath, dirnames, filenames in os.walk(repo):
            dirnames[:] = sorted(
                d for d in dirnames if d not in _EXCLUDE_DIRS and not d.endswith(".egg-info")
            )
            for fn in sorted(filenames):
                rels.append((Path(dirpath) / fn).relative_to(repo).as_posix())
    out: list[Path] = []
    for rel in sorted(set(rels)):
        if pack_for_path(rel) is None:
            continue
        p = repo / rel
        if p.is_file():
            out.append(p)
    return out


def index_repo(repo: Path, g: Graph) -> IndexReport:
    """Index a repo into g; incremental by sha256 (m1.md §3.4)."""
    repo = Path(repo)
    g.root = repo
    walked = walk_repo(repo)
    rels = [p.relative_to(repo).as_posix() for p in walked]
    stored = {
        r[0]: r[1] for r in _rows(g, "MATCH (f:File) RETURN f.path, f.sha256")
    }

    indexed = skipped = removed = n_symbols = n_refs = 0
    written: list[tuple[str, list]] = []  # (rel, imports) for the deferred pass
    for rel in rels:
        p = repo / rel
        source = p.read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        if stored.get(rel) == digest:
            skipped += 1
            continue
        pack = pack_for_path(rel)
        tree = parse_source(pack, rel, source)
        symbols, refs, imports = pack.extract(tree, source)
        replace_file(
            g,
            rel,
            pack.language_id,
            digest,
            p.stat().st_mtime_ns,
            symbols,
            refs,
            imports,
            lambda file, ref: resolve_ref(g, file, ref),
        )
        indexed += 1
        n_symbols += len(symbols)
        n_refs += len(refs)
        written.append((rel, imports))

    # Capture importers of removed targets BEFORE removal: DETACH DELETE
    # takes the incoming IMPORTS edges with it, so afterwards the graph no
    # longer records who depended on the removed file (m1.md §3.4).
    removed_rels = sorted(set(stored) - set(rels))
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
    unresolved = 0
    for rel, imports in written:
        refresh_resolution(g, rel, imports, lambda file, ref: resolve_ref(g, file, ref))
        unresolved += _rows(
            g,
            "MATCH (r:Ref) WHERE r.file = $f AND r.resolved = false RETURN count(r)",
            {"f": rel},
        )[0][0]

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
    # Added-importee refresh (m1.2.md §5b.2): a newly ADDED file has no
    # IMPORTS edge from a skipped importer yet, so the edge-based selection
    # above misses it. Whenever any file was written or removed this run,
    # also refresh EVERY skipped file that still has unresolved refs (cheap,
    # conservative). The importer then resolves without touching its bytes.
    if indexed + removed > 0:
        for (a,) in _rows(
            g, "MATCH (r:Ref) WHERE r.resolved = false RETURN DISTINCT r.file"
        ):
            affected.add(a)
    affected -= written_rels
    affected -= set(removed_rels)
    for rel in sorted(affected):
        p = repo / rel
        if not p.is_file():
            continue
        pack = pack_for_path(rel)
        source = p.read_bytes()  # skipped ⇒ hash-verified unchanged
        tree = parse_source(pack, rel, source)
        _, _, imports = pack.extract(tree, source)
        refresh_resolution(g, rel, imports, lambda file, ref: resolve_ref(g, file, ref))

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