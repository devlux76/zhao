"""Repo activation and language-neutral navigation over the v2 graph.

``activate_repo`` canonicalizes the root, opens/quarantines the per-repo store,
reconciles the undo journal BEFORE indexing, then runs the tracked+untracked
indexer. Path-taking reads resolve through :mod:`zhao.paths` (traversal and
escaping symlinks refuse ``outside_active_root`` before any disk read); pack
behavior is reached only through direct :class:`zhao.sdk` methods.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

import platformdirs

from zhao import embedder, fsio, indexer, journal, paths, plugins, store, vectors
from zhao.indexer import IndexReport
from zhao.plugins import PackRegistry
from zhao.sdk import BODY_OK, CALL_REF_KIND, EXTERNAL_REF_KIND

if TYPE_CHECKING:
    from zhao.embed_worker import EmbedWorker

STATE_DIR_ENV = "ZHAO_STATE_DIR"
SIGNATURE_LIMIT = 240
_RRF_K = 60
_VECTOR_K = 20
_FTS_QUERY = "CALL QUERY_FTS_INDEX('Symbol', 'symbol_fts', $q, top := 20) RETURN *"
_SYMBOL_COLS = ("s.id, s.file, s.name_path, s.kind, s.start_byte, s.end_byte, "
                "s.body_start, s.body_end, s.body_status, coalesce(s.signature, '')")
_SYMBOL_KEYS = ("id", "file", "name_path", "kind", "start_byte", "end_byte",
                "body_start", "body_end", "body_status", "signature")

class NavError(Exception):
    """Structured navigation refusal carrying one stable ``code``."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        self.code, self.message, self.extra = code, message, extra
        super().__init__(message)

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}

    def as_error(self) -> dict[str, Any]:
        return {"error": self.as_dict()}

@dataclass
class Repo:
    """One activated repo: open graph store, canonical root and paths."""

    store: store.GraphStore
    root: Path
    store_path: Path
    journal_path: Path
    rebuilt: dict[str, Any] | None = None
    recovered: dict[str, Any] = field(default_factory=dict)
    index: IndexReport | None = None
    embed: EmbedWorker | None = None

    def close(self) -> None:
        """Stop the embedding worker, then close the graph store unless the worker still owns it."""
        if self.embed is None or self.embed.close():
            store.close_store(self.store)

    def open_journal(self) -> journal.Journal:
        """Open this repo's undo journal for a write transaction."""
        return journal.open_journal(self.store_path)

# --- activation ------------------------------------------------------------

def state_dir_default(explicit: str | Path | None = None) -> Path:
    """Explicit dir, else non-empty ``ZHAO_STATE_DIR``, else platformdirs."""
    if explicit is not None:
        return Path(explicit)
    env = os.environ.get(STATE_DIR_ENV, "")
    return Path(env) if env.strip() else Path(platformdirs.user_data_dir("zhao"))

def store_path_for(root: str | Path, state_dir: str | Path | None = None) -> Path:
    """``<state>/repos/<sha256(str(canonical_root))[:16]>``."""
    leaf = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]
    return state_dir_default(state_dir) / "repos" / leaf

def activate_repo(
    path: str | Path, *, state_dir: str | Path | None = None,
    pack_registry: PackRegistry | None = None,
) -> Repo:
    """Open, recover and index ``path``; return the active :class:`Repo`."""
    reg = plugins.registry() if pack_registry is None else pack_registry
    try:
        root = paths.canonical_root(path)
    except paths.OutsideRepoError as exc:
        raise NavError("outside_active_root", str(exc)) from exc
    store_path = store_path_for(root, state_dir)
    try:
        graph, rebuilt = store.open_store(store_path, pack_registry=reg)
    except store.StoreLockedError as exc:
        raise NavError("store_locked", str(exc), store_path=str(store_path)) from exc
    journal_path = journal.repo_journal_path(store_path)
    try:
        recovered = journal.recover_on_activate(
            journal_path, root, store=graph, pack_registry=reg
        )
        report = indexer.index_repo(root, graph, pack_registry=reg)
    except BaseException:
        store.close_store(graph)
        raise
    return attach_embedder(
        Repo(
            store=graph, root=root, store_path=store_path, journal_path=journal_path,
            rebuilt=rebuilt, recovered=recovered, index=report,
        )
    )


def attach_embedder(repo: Repo) -> Repo:
    """Start the background vector worker when an endpoint is configured.

    One helper for every repo construction path (fresh activation and reattach),
    so a configured endpoint is never silently dropped.
    """
    if repo.embed is None:
        client = embedder.from_env()
        if client is not None:
            from zhao.embed_worker import EmbedWorker

            repo.embed = EmbedWorker(repo.store, repo.root, client)
            repo.embed.poke()
    return repo

# --- shared helpers --------------------------------------------------------

def _registry(reg: PackRegistry | None) -> PackRegistry:
    return plugins.registry() if reg is None else reg

def _resolve(repo: Repo, path: str) -> tuple[str, Path]:
    try:
        return paths.resolve_target(repo.root, str(path))
    except paths.OutsideRepoError as exc:
        raise NavError("outside_active_root", str(exc)) from exc

def _pack_for(rel: str, reg: PackRegistry) -> Any:
    pack = plugins.pack_for_path(rel, reg)
    if pack is None:
        suffix = Path(rel).suffix
        raise NavError(
            "unsupported_language",
            f"no language pack is installed for {suffix!r}",
            path=rel, suffix=suffix,
        )
    return pack

def _indexed_meta(repo: Repo, rel: str, disk_path: Path) -> tuple[str, int, int]:
    meta = store.file_map(repo.store).get(rel)
    if meta is None:
        if not disk_path.is_file():
            raise NavError("missing_file", f"{rel!r} is not on disk", path=rel)
        raise NavError("unindexed_file", f"{rel!r} is not indexed", path=rel)
    return meta

def _read_verified(repo: Repo, rel: str, disk_path: Path) -> tuple[bytes, str]:
    meta = _indexed_meta(repo, rel, disk_path)
    try:
        source = fsio.contained_read(repo.root, rel)
    except paths.OutsideRepoError as exc:
        raise NavError("outside_active_root", str(exc), path=rel) from exc
    except OSError as exc:
        raise NavError("missing_file", f"{rel!r} is not readable", path=rel) from exc
    digest = hashlib.sha256(source).hexdigest()
    if digest != meta[0]:
        retained = store.version_bytes(repo.store, meta[0])
        if retained is not None:
            return retained, meta[0]
        raise NavError(
            "stale_revision", f"{rel!r} changed on disk since it was indexed",
            path=rel, revision=digest, indexed_revision=meta[0],
        )
    return source, digest

def _bounded(raw: str, limit: int = SIGNATURE_LIMIT) -> str:
    return " ".join(raw.split())[:limit]
def _signature(stored: str, source: bytes | None, start: int, body_start: int) -> str:
    if stored:
        return _bounded(stored)
    if source is None or body_start < start:
        return ""
    return _bounded(source[start:body_start].decode("utf-8", "replace"))

def _record(row: Sequence[Any], source: bytes | None = None) -> dict[str, Any]:
    rec = dict(zip(_SYMBOL_KEYS, row))
    rec["signature"] = _signature(
        rec["signature"] or "", source, rec["start_byte"], rec["body_start"]
    )
    return rec

def _read_source_or_none(repo: Repo, rel: str) -> bytes | None:
    meta = store.file_map(repo.store).get(rel)
    if meta is None:
        return None
    try:
        source = fsio.contained_read(repo.root, rel)
    except OSError:
        return None
    if hashlib.sha256(source).hexdigest() == meta[0]:
        return source
    return store.version_bytes(repo.store, meta[0])

def _matching_rows(repo: Repo, name: str, reg: PackRegistry) -> list[Sequence[Any]]:
    rows = store.rows(
        repo.store,
        f"MATCH (s:Symbol) WHERE s.name_path = $n OR s.name_path ENDS WITH $slash "
        "OR s.name_path ENDS WITH $dot OR s.name_path CONTAINS $mid "
        f"OR s.name_path STARTS WITH $head RETURN {_SYMBOL_COLS} "
        "ORDER BY s.file, s.start_byte",
        {"n": name, "slash": "/" + name, "dot": "." + name,
         "mid": "/" + name + "/", "head": name + "/"},
    )
    matched: list[Sequence[Any]] = []
    for row in rows:
        pack = plugins.pack_for_path(row[1], reg)
        if pack is not None and (row[2] == name or pack.matches_bare_name(row[2], name)):
            matched.append(row)
    return [row for row in matched if row[2] == name] + [
        row for row in matched if row[2] != name
    ]

def _matching_ids(repo: Repo, name: str, reg: PackRegistry) -> list[int]:
    return [int(row[0]) for row in _matching_rows(repo, name, reg)]

def status(
    repo: Repo, *, pack_registry: PackRegistry | None = None,
    registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Index counts, unresolved/external buckets, stale paths and pack state."""
    reg = _registry(pack_registry if pack_registry is not None else registry)
    unresolved = store.rows(
        repo.store,
        "MATCH (r:Ref) WHERE r.resolved = false AND r.kind = $kind RETURN count(r)",
        {"kind": CALL_REF_KIND},
    )[0][0]
    external = store.rows(
        repo.store,
        "MATCH (r:Ref) WHERE r.resolved = false AND r.kind = $kind RETURN count(r)",
        {"kind": EXTERNAL_REF_KIND},
    )[0][0]
    pack_view = reg.status()
    return {
        "files": store.rows(repo.store, "MATCH (f:File) RETURN count(f)")[0][0],
        "symbols": store.rows(repo.store, "MATCH (s:Symbol) RETURN count(s)")[0][0],
        "refs": store.rows(repo.store, "MATCH (r:Ref) RETURN count(r)")[0][0],
        "unresolved": unresolved, "external": external,
        "stale": indexer.stale_files(repo.root, repo.store, pack_registry=reg),
        "packs": pack_view["packs"], "pack_errors": pack_view["pack_errors"],
        "embeddings": vectors.counts(repo.store, embedder.CONTRACT),
    }


def _staged_hit(overlay: Mapping[str, bytes] | None, rel: str) -> bytes | None:
    """Staged bytes of ``rel`` when the transaction overlay holds it, else None."""
    return None if overlay is None else overlay.get(rel)

def _overlay_rows(pack: Any, rel: str, source: bytes) -> list[tuple[Any, ...]]:
    """Graph-shaped symbol rows for staged bytes, extracted in memory (negative ids, file order)."""
    symbols = sorted(store.extract_cached(pack, rel, source).symbols, key=lambda s: s.start_byte)
    return [
        (-(i + 1), rel, sym.name_path, sym.kind, sym.start_byte, sym.end_byte,
         sym.body_start, sym.body_end, sym.body_status, store.symbol_signature(source, sym))
        for i, sym in enumerate(symbols)
    ]


def outline(
    repo: Repo, path: str, *, pack_registry: PackRegistry | None = None,
    overlay: Mapping[str, bytes] | None = None,
) -> dict[str, Any]:
    """Bounded symbol headers for one verified file revision (no bodies).

    A path held in ``overlay`` (staged bytes of a transaction) is read from the overlay.
    """
    reg = _registry(pack_registry)
    rel, disk_path = _resolve(repo, path)
    pack = _pack_for(rel, reg)
    staged = _staged_hit(overlay, rel)
    if staged is not None:
        rows = _overlay_rows(pack, rel, staged)
        return {
            "path": rel, "revision": hashlib.sha256(staged).hexdigest(), "overlay": True,
            "symbols": [_record(r, staged) for r in rows],
        }
    source, revision = _read_verified(repo, rel, disk_path)
    rows = store.rows(
        repo.store,
        f"MATCH (s:Symbol) WHERE s.file = $f RETURN {_SYMBOL_COLS} "
        "ORDER BY s.start_byte", {"f": rel},
    )
    return {"path": rel, "revision": revision, "symbols": [_record(r, source) for r in rows]}

def inspect(
    repo: Repo, path: str, name_path: str | None = None, *,
    include_source: bool = True, include_body: bool = True,
    pack_registry: PackRegistry | None = None,
    overlay: Mapping[str, bytes] | None = None,
) -> dict[str, Any]:
    """One symbol with revision, signature and pinned source/body slices."""
    reg = _registry(pack_registry)
    rel, disk_path = _resolve(repo, path)
    pack = _pack_for(rel, reg)
    staged = _staged_hit(overlay, rel)
    if staged is not None:
        source, revision = staged, hashlib.sha256(staged).hexdigest()
        rows = _overlay_rows(pack, rel, staged)
    else:
        source, revision = _read_verified(repo, rel, disk_path)
        rows = store.rows(
            repo.store,
            f"MATCH (s:Symbol) WHERE s.file = $f RETURN {_SYMBOL_COLS} "
            "ORDER BY s.start_byte", {"f": rel},
        )
    if name_path is None:
        candidates = list(rows)
    else:
        candidates = [row for row in rows if row[2] == name_path]
        if not candidates:
            candidates = [row for row in rows if pack.matches_bare_name(row[2], name_path)]
    if not candidates:
        raise NavError("unknown_target", f"no symbol matches {name_path!r} in {rel!r}",
                       path=rel, name_path=name_path)
    if len(candidates) > 1:
        raise NavError(
            "ambiguous_target", f"{len(candidates)} symbols match {name_path!r} in {rel!r}",
            path=rel, name_path=name_path,
            candidates=[{"path": rel, "name_path": row[2],
                         "start_byte": row[4], "end_byte": row[5]} for row in candidates],
        )
    rec = _record(candidates[0], source)
    rec["revision"], rec["path"] = revision, rel
    if staged is not None:
        rec["overlay"] = True
    if include_source:
        rec["source"] = source[rec["start_byte"]:rec["end_byte"]].decode("utf-8", "replace")
    if include_body:
        rec["body"] = (
            source[rec["body_start"]:rec["body_end"]].decode("utf-8", "replace")
            if rec["body_status"] == BODY_OK else None
        )
    return rec

def where(
    repo: Repo, name: str, *, pack_registry: PackRegistry | None = None
) -> list[dict[str, Any]]:
    """Declarations matching an exact name_path or a pack bare-name form."""
    reg = _registry(pack_registry)
    records: list[dict[str, Any]] = []
    for row in _matching_rows(repo, name, reg):
        source = None if row[9] else _read_source_or_none(repo, row[1])
        records.append(_record(row, source))
    return records

def _declaration_head_drops(
    repo: Repo, rows: Sequence[Sequence[Any]], reg: PackRegistry
) -> set[int]:
    pending: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if row[0] == row[5] and row[1] in (row[6], None):
            pending.setdefault(row[5], []).append(index)
    drops: set[int] = set()
    for rel, indexes in pending.items():
        pack = plugins.pack_for_path(rel, reg)
        meta = store.file_map(repo.store).get(rel)
        if pack is None or meta is None:
            continue
        try:
            source = fsio.contained_read(repo.root, rel)
        except OSError:
            continue
        if hashlib.sha256(source).hexdigest() != meta[0]:
            continue
        tree = store.parse_cached(pack, rel, source)
        for index in indexes:
            row = rows[index]
            if pack.is_declaration_head(tree, row[2], row[3], row[6]):
                drops.add(index)
    return drops

def uses(
    repo: Repo, name_path: str, *, file: str | None = None, exact: bool = False,
    pack_registry: PackRegistry | None = None,
) -> list[dict[str, Any]]:
    """Resolved reference sites, dropping definition clause-head self-spans."""
    reg = _registry(pack_registry)
    if file is not None:
        ids = [int(row[0]) for row in store.rows(
            repo.store,
            "MATCH (s:Symbol) WHERE s.file = $f AND s.name_path = $n RETURN s.id",
            {"f": file, "n": name_path},
        )]
    elif exact:
        ids = [int(row[0]) for row in store.rows(
            repo.store, "MATCH (s:Symbol) WHERE s.name_path = $n RETURN s.id",
            {"n": name_path},
        )]
    else:
        ids = _matching_ids(repo, name_path, reg)
    if not ids:
        return []
    rows = store.rows(
        repo.store,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.id IN $ids "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN r.file, enc.name_path, r.start_byte, r.end_byte, r.kind, "
        "s.file, s.name_path", {"ids": ids},
    )
    drops = _declaration_head_drops(repo, rows, reg)
    hits = [{"file": r[0], "in_symbol": r[1], "start_byte": r[2], "end_byte": r[3],
             "kind": r[4], "target_file": r[5], "target_name_path": r[6]}
            for i, r in enumerate(rows) if i not in drops]
    return sorted(hits, key=lambda hit: (hit["file"], hit["start_byte"]))

def uses_of_definition(
    repo: Repo, name_path: str, file: str, *,
    pack_registry: PackRegistry | None = None,
) -> list[dict[str, Any]]:
    """Callers of a definition, repo-wide only when the pack says so."""
    reg = _registry(pack_registry)
    pack = plugins.pack_for_path(file, reg)
    if pack is not None and pack.has_global_symbol_name(name_path):
        return uses(repo, name_path, exact=True, pack_registry=reg)
    return uses(repo, name_path, file=file, pack_registry=reg)

def impact(
    repo: Repo, name_path: str, depth: int = 3, *,
    pack_registry: PackRegistry | None = None,
) -> list[list[str]]:
    """Layered users-of-users BFS; module-level refs become ``file:<path>``."""
    by_name = store.name_path_map(repo.store)
    frontier = list(by_name.get(name_path, []))
    if not frontier:
        return []
    visited, layers = {name_path}, []
    for _ in range(max(0, depth)):
        rows = store.rows(
            repo.store,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.id IN $ids "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
            "RETURN r.file, enc.name_path", {"ids": frontier},
        )
        users = {enc if enc is not None else f"file:{path}" for path, enc in rows}
        fresh = sorted(users - visited)
        if not fresh:
            break
        layers.append(fresh)
        visited.update(fresh)
        names = [user for user in fresh if not user.startswith("file:")]
        if not names:
            break
        frontier = [sid for name in names for sid in by_name.get(name, [])]
        if not frontier:
            break
    return layers

def _graph_hits(repo: Repo, token: str, *, prefix: bool) -> list[dict[str, Any]]:
    clause = (
        "lower(s.name_path) STARTS WITH $n OR lower(s.name_path) CONTAINS $seg"
        if prefix else "lower(s.name_path) = $n OR lower(s.name_path) ENDS WITH $seg"
    )
    rows = store.rows(
        repo.store,
        f"MATCH (s:Symbol) WHERE {clause} RETURN {_SYMBOL_COLS} "
        "ORDER BY s.file, s.start_byte", {"n": token, "seg": "/" + token},
    )
    return [{**_record(row), "score": 1.0} for row in rows]

def _fts_hits(repo: Repo, query: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for node, score in store.rows(repo.store, _FTS_QUERY, {"q": query}):
        rec = {key: node.get(key) for key in _SYMBOL_KEYS if key in node}
        rec["signature"] = rec.get("signature") or ""
        rec["score"] = float(score)
        hits.append(rec)
    return hits

def search(
    repo: Repo, query: str, *, pack_registry: PackRegistry | None = None
) -> list[dict[str, Any]]:
    """Identifier search: FTS first, exact graph match for digits/lowercase."""
    tokens = [token.strip().lower() for token in query.split()]
    if not tokens:
        return []
    hits: dict[Any, dict[str, Any]] = {}

    def add(candidate: dict[str, Any]) -> None:
        key = candidate.get("id")
        if key not in hits or candidate["score"] > hits[key]["score"]:
            hits[key] = candidate

    for raw in tokens:
        token = raw.rstrip("*")
        if not token:
            continue
        if any(ch.isdigit() for ch in token):
            found = _graph_hits(repo, token, prefix=False)
        else:
            found = _fts_hits(repo, token + "*") or _fts_hits(repo, token)
            found = found or _graph_hits(repo, token, prefix=True)
        for hit in found:
            add(hit)
    name_hits = sorted(hits.values(), key=lambda hit: -hit["score"])
    if repo.embed is None or not _semantic_query(query):
        return name_hits
    return _fuse_hits(repo.store, repo.embed.client, name_hits, query)


def _semantic_query(query: str) -> bool:
    """Plain-language queries get vector hits; a single identifier (or its prefix ``foo*``) stays name-only."""
    stem = query.strip().removesuffix("*")
    return len(stem.split()) >= 2 or not stem.isidentifier()


def _fuse_hits(
    s: store.GraphStore, client: embedder.Embedder, name_hits: list[dict[str, Any]], query: str
) -> list[dict[str, Any]]:
    """Reciprocal rank fusion of name hits with the nearest vector hits."""
    try:
        vector = client.query(query)
    except embedder.EmbeddingError:
        return name_hits
    nearest = vectors.nearest(s, embedder.CONTRACT, vector, _VECTOR_K)
    rows = store.rows(
        s, f"MATCH (s:Symbol) WHERE s.id IN $ids RETURN {_SYMBOL_COLS}",
        {"ids": [sid for sid, _ in nearest]},
    )
    records = {rec["id"]: rec for rec in (_record(row) for row in rows)}
    fused: dict[Any, dict[str, Any]] = {}
    for rank, hit in enumerate(name_hits, start=1):
        fused[hit["id"]] = {**hit, "source": "name", "score": 1 / (_RRF_K + rank)}
    for rank, (sid, distance) in enumerate(nearest, start=1):
        share = 1 / (_RRF_K + rank)
        if sid in fused:
            fused[sid]["score"] += share
            fused[sid]["source"] = "both"
            fused[sid]["distance"] = distance
        else:
            fused[sid] = {**records[sid], "source": "vector", "distance": distance, "score": share}
    return sorted(fused.values(), key=lambda hit: -hit["score"])

def diagnostics(
    repo: Repo, path: str, *, source: bytes | None = None,
    pack_registry: PackRegistry | None = None,
    overlay: Mapping[str, bytes] | None = None,
) -> dict[str, Any]:
    """Live parse errors plus unresolved/external refs from the index.

    A path held in ``overlay`` is parsed from the staged bytes without disk or index
    verification; ``indexed_revision`` is then the committed revision (None if unindexed).
    """
    reg = _registry(pack_registry)
    rel, disk_path = _resolve(repo, path)
    pack = _pack_for(rel, reg)
    staged = _staged_hit(overlay, rel)
    if staged is not None:
        source = staged
        meta = store.file_map(repo.store).get(rel)
    else:
        meta = _indexed_meta(repo, rel, disk_path)
        if source is None:
            try:
                source = fsio.contained_read(repo.root, rel)
            except paths.OutsideRepoError as exc:
                raise NavError("outside_active_root", str(exc), path=rel) from exc
            except OSError as exc:
                raise NavError("missing_file", f"{rel!r} is not readable", path=rel) from exc
    revision = hashlib.sha256(source).hexdigest()
    indexed = None if meta is None else meta[0]
    tree = store.parse_cached(pack, rel, source)
    parse_errors: list[dict[str, Any]] = []
    root_node = getattr(tree, "root_node", None)
    if root_node is not None:
        stack = [root_node]
        while stack:
            node = stack.pop()
            if node.type == "ERROR" or node.is_missing:
                parse_errors.append({"start_byte": node.start_byte,
                                     "end_byte": node.end_byte, "type": node.type})
            stack.extend(node.children)
    rows = store.rows(
        repo.store,
        "MATCH (r:Ref) WHERE r.file = $f AND r.resolved = false "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN r.target_name, r.kind, r.start_byte, r.end_byte, enc.name_path",
        {"f": rel},
    )
    unresolved: list[dict[str, Any]] = []
    external: list[dict[str, Any]] = []
    for target_name, kind, start, end, enc in rows:
        bucket = external if kind == EXTERNAL_REF_KIND else unresolved
        if kind not in (EXTERNAL_REF_KIND, CALL_REF_KIND):
            continue
        bucket.append(
            {"file": rel, "target_name": pack.display_target_name(target_name),
             "kind": kind, "start_byte": start, "end_byte": end, "in_symbol": enc}
        )
    result: dict[str, Any] = {
        "path": rel, "revision": revision, "indexed_revision": indexed,
        "graph_stale": revision != indexed, "parse_errors": parse_errors,
        "unresolved": unresolved, "external": external,
    }
    if staged is not None:
        result["overlay"] = True
    return result

__all__ = [
    "STATE_DIR_ENV", "NavError", "Repo", "state_dir_default", "store_path_for",
    "activate_repo", "status", "outline", "inspect", "where", "uses",
    "uses_of_definition", "impact", "search", "diagnostics",
]
