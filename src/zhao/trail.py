"""Task-scoped reading list: seeds, personalized PageRank walk, budgeted pack (spec section 5)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from zhao import embedder, nav, plugins, store, vectors

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
# A stack-trace frame ends with ``..., in NAME``; prose like "in the middle"
# does not, so requiring end-of-line keeps sentence words out.
_STACK_FRAME = re.compile(r"\bin\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", re.MULTILINE)
_SNAKE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+")
_CAMEL = re.compile(r"[A-Za-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+")
_DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
# ``a.py`` and ``Mod.fun`` are both dotted; only the latter is a name.
_FILE_SUFFIXES = frozenset(
    "py js ts tsx jsx go rs rb java c h cc cpp cs md json toml yml yaml txt "
    "html css sh ex exs erl hs kt swift php scala clj".split()
)
_MAX_IDENTIFIERS = 20
_DAMPING = 0.85
_ITERATIONS = 20
_HOPS = 3
_MIN_SIMILARITY = 0.25
_UNRESOLVED_WEIGHT = 0.5
_FULL_SHARE = 0.6
_EDGE_QUERY = (
    "MATCH (caller:Symbol)<-[:IN_SYMBOL]-(r:Ref)-[:USES]->(callee:Symbol) "
    "WHERE caller.id IN $ids OR callee.id IN $ids "
    "RETURN caller.id, callee.id, coalesce(r.resolved, true)"
)
# Distinguishes "no query vector" from "not computed yet" (an interactive caller
# may resolve it before opening a read view).
_UNSET = object()


def trail(
    repo: nav.Repo, task: str, *, budget: int = 4000, files: list[str] | None = None,
    names: list[str] | None = None, client: embedder.Embedder | None = None, k: int = 12,
    pack_registry: plugins.PackRegistry | None = None,
    overlay: Mapping[str, bytes] | None = None,
    vector: list[float] | None | object = _UNSET,
) -> dict[str, Any]:
    """Rank the definitions relevant to ``task`` and pack them into ``budget`` tokens.

    ``vector`` lets an interactive caller resolve the query before it opens a
    read view (the embedder round-trip must not pin a reader connection).
    """
    reg = plugins.registry() if pack_registry is None else pack_registry
    client = client if client is not None else (repo.embed.client if repo.embed else None)
    if vector is _UNSET:
        vector = _query_vector(client, task)
    with store.read_view(repo.store):
        seeds = {
            "files": _file_seeds(repo, files or []),
            "names": _name_seeds(repo, names or [], reg),
            "identifiers": _name_seeds(repo, _identifiers(task), reg),
            "vector": _vector_seeds(repo, vector, k),
        }
        seed_ids = {sid for group in seeds.values() for sid in group}
        scores = _walk(repo, seed_ids, vector) if seed_ids else {}
        ranked = sorted(scores.items(), key=lambda pair: -pair[1])
        text, items = _pack(repo, ranked, budget, overlay=overlay, reg=reg)
        counts = vectors.counts(repo.store, embedder.CONTRACT)
    return {
        "trail": text,
        "items": items,
        "seeds": seeds,
        "embedded": {"done": counts["embedded"], "total": counts["total"]},
        "mode": "hybrid" if vector is not None else "names-only",
    }


def _query_vector(client: embedder.Embedder | None, task: str) -> list[float] | None:
    if client is None:
        return None
    try:
        return client.query(task)
    except embedder.EmbeddingError:
        return None


def _identifiers(task: str) -> list[str]:
    """Identifier-shaped names in ``task`` (snake_case, camelCase, ``Mod.fun``).

    Bare prose words are not seeds: ``nav._matching_rows`` is fuzzy, so a common
    word would sweep in unrelated definitions and outrank the vector hits. The
    exception is a stack-trace frame (``..., in parse``), where the bare name is
    the point.
    """
    shaped = [token for token in _WORD.findall(task) if _identifier_shaped(token)]
    frames = _STACK_FRAME.findall(task)
    return list(dict.fromkeys([*shaped, *frames]))[:_MAX_IDENTIFIERS]


def _identifier_shaped(token: str) -> bool:
    if "." in token and token.rsplit(".", 1)[1].lower() in _FILE_SUFFIXES:
        return False
    return any(
        pattern.fullmatch(token) for pattern in (_SNAKE, _CAMEL, _DOTTED)
    )


def _file_seeds(repo: nav.Repo, files: list[str]) -> list[int]:
    paths = [nav._resolve(repo, path)[0] for path in files]
    if not paths:
        return []
    rows = store.rows(
        repo.store,
        "MATCH (f:File)-[:DEFINES]->(s:Symbol) WHERE f.path IN $paths RETURN s.id ORDER BY s.id",
        {"paths": paths},
    )
    return [int(row[0]) for row in rows]


def _name_seeds(repo: nav.Repo, names: list[str], reg: plugins.PackRegistry) -> list[int]:
    return list(dict.fromkeys(sid for name in names for sid in nav._matching_ids(repo, name, reg)))


def _vector_seeds(repo: nav.Repo, vector: list[float] | None, k: int) -> list[int]:
    if vector is None:
        return []
    return [sid for sid, _ in vectors.nearest(repo.store, embedder.CONTRACT, vector, k)]


def _walk(repo: nav.Repo, seed_ids: set[int], vector: list[float] | None) -> dict[int, float]:
    adj = _neighbourhood(repo, seed_ids)
    scores = _ppr(adj, seed_ids)
    if vector is None:
        return scores
    return _weigh_by_similarity(repo, scores, seed_ids, vector)


def _neighbourhood(repo: nav.Repo, seed_ids: set[int]) -> dict[int, dict[int, float]]:
    """Undirected call-edge graph within ``_HOPS`` hops of the seeds."""
    adj: dict[int, dict[int, float]] = {sid: {} for sid in seed_ids}
    frontier = set(seed_ids)
    for _ in range(_HOPS):
        rows = store.rows(repo.store, _EDGE_QUERY, {"ids": sorted(frontier)})
        fresh: set[int] = set()
        for caller, callee, resolved in rows:
            weight = 1.0 if resolved else _UNRESOLVED_WEIGHT
            for a, b in ((caller, callee), (callee, caller)):
                if b not in adj:
                    fresh.add(b)
                adj.setdefault(a, {})[b] = max(adj.get(a, {}).get(b, 0.0), weight)
                adj.setdefault(b, {})
        frontier = fresh
    return adj


def _ppr(adj: dict[int, dict[int, float]], seed_ids: set[int]) -> dict[int, float]:
    """Personalized PageRank with a uniform restart over the seeds."""
    restart = {n: (1 / len(seed_ids) if n in seed_ids else 0.0) for n in adj}
    out = {n: sum(nbrs.values()) for n, nbrs in adj.items()}
    score = dict(restart)
    for _ in range(_ITERATIONS):
        dangling = sum(score[n] for n in adj if out[n] == 0)
        nxt = {n: (1 - _DAMPING + _DAMPING * dangling) * restart[n] for n in adj}
        for n, nbrs in adj.items():
            if out[n] == 0:
                continue
            for m, weight in nbrs.items():
                nxt[m] += _DAMPING * score[n] * weight / out[n]
        score = nxt
    return score


def _weigh_by_similarity(
    repo: nav.Repo, scores: dict[int, float], seed_ids: set[int], vector: list[float]
) -> dict[int, float]:
    """Scale non-seed scores by cosine similarity; drop those below the cutoff.

    Non-seeds without a stored vector are kept unweighted.
    """
    others = [sid for sid in scores if sid not in seed_ids]
    sims = _similarities(repo, others, vector)
    weighed: dict[int, float] = {}
    for sid, score in scores.items():
        sim = None if sid in seed_ids else sims.get(sid)
        if sim is None:
            weighed[sid] = score
        elif sim >= _MIN_SIMILARITY:
            weighed[sid] = score * sim
    return weighed


def _similarities(repo: nav.Repo, ids: list[int], vector: list[float]) -> dict[int, float]:
    if not ids:
        return {}
    rows = store.rows(
        repo.store,
        "MATCH (e:Embedding) WHERE e.symbol_id IN $ids AND e.contract = $c "
        "RETURN e.symbol_id, e.vec",
        {"ids": ids, "c": embedder.CONTRACT},
    )
    return {int(sid): sum(a * b for a, b in zip(vec, vector)) for sid, vec in rows}


def _pack(
    repo: nav.Repo, ranked: list[tuple[int, float]], budget: int, *,
    overlay: Mapping[str, bytes] | None = None,
    reg: plugins.PackRegistry,
) -> tuple[str, list[dict[str, Any]]]:
    """Full bodies up to 60% of the char budget, then signatures; no line emitted twice."""
    limit = budget * 4
    full_cut = limit * _FULL_SHARE
    records = _records(repo, [sid for sid, _ in ranked], overlay=overlay, reg=reg)
    parts: list[str] = []
    items: list[dict[str, Any]] = []
    full_ranges: dict[str, list[tuple[int, int]]] = {}
    used = 0
    for rank, (sid, _) in enumerate(ranked, start=1):
        if sid not in records:
            continue
        rec, source = records[sid]
        start, end = _line(source, rec["start_byte"]), _line(source, rec["end_byte"])
        if _overlaps(full_ranges.get(rec["file"], []), start, end):
            continue
        body = _body(source, rec)
        # A body that would cross the full-body share is offered as a signature
        # instead, so one large definition cannot consume the whole budget.
        forms = [("full", body)] if used + len(body) <= full_cut else []
        entries = [(form, f"{rec['file']}:{start}-{end}\n{text}\n")
                   for form, text in [*forms, ("signature", rec["signature"])] if text]
        fitting = [(form, entry) for form, entry in entries if used + len(entry) <= limit]
        if not fitting:
            continue
        form, entry = fitting[0]
        if form == "full":
            full_ranges.setdefault(rec["file"], []).append((start, end))
        parts.append(entry)
        used += len(entry)
        item = {
            "name_path": rec["name_path"], "file": rec["file"], "start": start,
            "end": end, "form": form, "rank": rank,
        }
        if rec.get("overlay"):
            item["overlay"] = True
        items.append(item)
    return "".join(parts), items


def _records(
    repo: nav.Repo, ids: list[int], *,
    overlay: Mapping[str, bytes] | None = None,
    reg: plugins.PackRegistry,
) -> dict[int, tuple[dict[str, Any], bytes | None]]:
    rows = store.rows(
        repo.store, f"MATCH (s:Symbol) WHERE s.id IN $ids RETURN {nav._SYMBOL_COLS}", {"ids": ids}
    )
    sources: dict[str, tuple[bytes | None, bool]] = {}
    staged_rows: dict[str, dict[str, tuple[Any, ...]]] = {}
    found: dict[int, tuple[dict[str, Any], bytes | None]] = {}
    for row in rows:
        sid, file = int(row[0]), row[1]
        if file not in sources:
            staged = None if overlay is None else overlay.get(file)
            if staged is not None:
                pack = nav._pack_for(file, reg)
                if pack is not None:
                    staged_rows[file] = {
                        alt[2]: alt for alt in nav._overlay_rows(pack, file, staged)
                    }
                    sources[file] = (staged, True)
                else:
                    sources[file] = (nav._read_source_or_none(repo, file), False)
            else:
                sources[file] = (nav._read_source_or_none(repo, file), False)
        source, is_staged = sources[file]
        rec = nav._record(row, source)
        if is_staged:
            # Committed ids carry committed offsets; re-anchor to the staged symbol
            # with the same name so the packed body is the staged text, not a slice
            # of stale byte ranges.
            alt = staged_rows.get(file, {}).get(rec["name_path"])
            if alt is not None:
                rec = nav._record(alt, source)
                rec["overlay"] = True
        found[sid] = (rec, source)
    return found


def _body(source: bytes | None, rec: dict[str, Any]) -> str:
    if source is None:
        return ""
    return source[rec["start_byte"]:rec["end_byte"]].decode("utf-8", "replace")


def _line(source: bytes | None, offset: int) -> int:
    return 1 if source is None else source.count(b"\n", 0, offset) + 1


def _overlaps(ranges: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(lo <= end and start <= hi for lo, hi in ranges)
