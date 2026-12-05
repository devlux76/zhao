"""Bring a repo's definition vectors up to date (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

import hashlib

from zhao import embedder, fsio, paths, store, vectors


def embed_text(file: str, name_path: str, signature: str, body: str) -> str:
    """The text embedded for one definition: a short header, then its source."""
    return f"{file} {name_path}\n{signature}\n{body}"


def sync(
    s, root, client: embedder.Embedder, *, batch: int = embedder.BATCH, stop=None
) -> dict[str, int]:
    """Embed every definition whose text changed; returns {"adopted", "embedded", "pruned", "total"}.

    "adopted" counts definitions whose vector was already current or copied from a stored
    vector with the same text hash, so it needed no embedder call. Text is sliced from the
    indexed revision's bytes; a file that changed on disk without reindexing is skipped
    rather than embedded at stale offsets.
    """
    texts, hashes, total = wanted(s, root)
    todo = vectors.adopt(s, embedder.CONTRACT, hashes)
    written: list[tuple[int, str, list[float]]] = []
    for start in range(0, len(todo), batch):
        if stop is not None and stop.is_set():
            break
        chunk = todo[start : start + batch]
        vecs = client.documents([texts[sid] for sid in chunk])
        written.extend((sid, hashes[sid], vec) for sid, vec in zip(chunk, vecs))
    if written:
        vectors.upsert(s, embedder.CONTRACT, written)

    return {
        "adopted": len(hashes) - len(todo),
        "embedded": len(written),
        "pruned": vectors.prune(s),
        "total": total,
    }


def wanted(s, root) -> tuple[dict[int, tuple[str, str]], dict[int, str], int]:
    """(id -> (title, text), id -> text_hash, symbol count) from the indexed revision's bytes."""
    rows = store.rows(
        s,
        "MATCH (sym:Symbol) RETURN sym.id, sym.file, sym.name_path, sym.signature, "
        "sym.start_byte, sym.end_byte ORDER BY sym.file, sym.start_byte",
    )
    files = store.file_map(s)
    sources: dict[str, bytes | None] = {}
    texts: dict[int, tuple[str, str]] = {}
    hashes: dict[int, str] = {}
    for sid, file, name_path, signature, start, end in rows:
        if file not in sources:
            meta = files.get(file)
            sources[file] = (
                _indexed_source(s, root, file, meta[0]) if meta is not None else None
            )
        source = sources[file]
        if source is None:
            continue
        title = f"{file}:{name_path}"
        text = embed_text(file, name_path, signature, _body(source, start, end))
        texts[sid] = (title, text)
        hashes[sid] = hashlib.sha256(text.encode()).hexdigest()
    return texts, hashes, len(rows)


def _indexed_source(s, root, file: str, digest: str) -> bytes | None:
    """Bytes of the indexed revision: the cached extraction input, else a verified read."""
    source = store.cached_source(digest)
    if source is not None:
        return source
    try:
        data = fsio.contained_read(root, file)
    except (OSError, paths.OutsideRepoError):
        return None
    return data if hashlib.sha256(data).hexdigest() == digest else None


def _body(source: bytes, start: int, end: int) -> str:
    return source[start:end].decode("utf-8", "replace")
