"""Bring a repo's definition vectors up to date (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

import hashlib

from zhao import embedder, fsio, store, vectors


def embed_text(file: str, name_path: str, signature: str, body: str) -> str:
    """The text embedded for one definition: a short header, then its source."""
    return f"{file} {name_path}\n{signature}\n{body}"


def sync(s, root, client: embedder.Embedder, *, batch: int = embedder.BATCH) -> dict[str, int]:
    """Embed every definition whose text changed; returns {"adopted", "embedded", "pruned", "total"}.

    "adopted" counts definitions whose vector was already current or copied from a stored
    vector with the same text hash, so it needed no embedder call.
    """
    rows = store.rows(
        s,
        "MATCH (sym:Symbol) RETURN sym.id, sym.file, sym.name_path, sym.signature, "
        "sym.start_byte, sym.end_byte ORDER BY sym.file, sym.start_byte",
    )
    sources = {file: _source(root, file) for file in {row[1] for row in rows}}
    texts = {
        sid: (f"{file}:{name_path}", embed_text(file, name_path, signature, _body(sources[file], start, end)))
        for sid, file, name_path, signature, start, end in rows
        if sources[file] is not None
    }
    hashes = {sid: hashlib.sha256(text.encode()).hexdigest() for sid, (_, text) in texts.items()}

    todo = vectors.adopt(s, embedder.CONTRACT, hashes)
    for start in range(0, len(todo), batch):
        chunk = todo[start : start + batch]
        vecs = client.documents([texts[sid] for sid in chunk])
        vectors.upsert(s, embedder.CONTRACT, [(sid, hashes[sid], vec) for sid, vec in zip(chunk, vecs)])

    return {
        "adopted": len(hashes) - len(todo),
        "embedded": len(todo),
        "pruned": vectors.prune(s),
        "total": len(rows),
    }


def _source(root, file: str) -> bytes | None:
    try:
        return fsio.contained_read(root, file)
    except OSError:
        return None


def _body(source: bytes, start: int, end: int) -> str:
    return source[start:end].decode("utf-8", "replace")
