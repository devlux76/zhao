"""Bring a repo's definition vectors up to date (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import os

from zhao import embedder, fsio, paths, store, vectors

CONCURRENCY_ENV = "ZHAO_EMBED_CONCURRENCY"
BATCH_ENV = "ZHAO_EMBED_BATCH"


def _env_positive_int(name: str, default: int) -> int:
    """Positive integer from ``name``; unset, invalid or <= 0 gives ``default``."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def concurrency() -> int:
    """Embedding calls kept in flight: ``ZHAO_EMBED_CONCURRENCY`` or cpu - 1."""
    return _env_positive_int(CONCURRENCY_ENV, max(1, (os.cpu_count() or 2) - 1))


def batch_size(default: int = embedder.BATCH) -> int:
    """Definitions per embedder call: ``ZHAO_EMBED_BATCH`` when positive."""
    return _env_positive_int(BATCH_ENV, default)


def _embed(
    client: embedder.Embedder, texts: dict[int, tuple[str, str]], chunk: list[int]
) -> list[list[float]]:
    """Worker-thread half of ``sync``: call the embedder, never the store."""
    return client.documents([texts[sid] for sid in chunk])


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

    Batches are submitted greedily to a pool of ``concurrency()`` threads; only this
    thread touches the store, collecting finished batches from ``as_completed`` and
    upserting each group as it arrives. With ``stop`` set, no further batch is submitted,
    batches that have not started are cancelled, and results arriving after that are
    discarded instead of written.
    """
    texts, hashes, total = wanted(s, root)
    todo = vectors.adopt(s, embedder.CONTRACT, hashes)
    size = batch_size(batch)
    workers = concurrency()
    chunks = [todo[start : start + size] for start in range(0, len(todo), size)]
    pending = iter(chunks)
    embedded = 0
    failure: Exception | None = None
    stopped = False

    def is_stopped() -> bool:
        return stop is not None and stop.is_set()

    # Worker threads call only the embedder; every store write happens on this thread.
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        in_flight: dict[concurrent.futures.Future, list[int]] = {}

        def submit_more() -> None:
            nonlocal stopped
            while len(in_flight) < workers:
                if is_stopped():
                    stopped = True
                    return
                try:
                    chunk = next(pending)
                except StopIteration:
                    return
                in_flight[pool.submit(_embed, client, texts, chunk)] = chunk

        submit_more()
        while in_flight:
            # Collect one finished batch at a time and immediately refill its slot,
            # so the queue stays greedy and progress is visible as it happens.
            for done in concurrent.futures.as_completed(set(in_flight)):
                chunk = in_flight.pop(done)
                if is_stopped():
                    stopped = True
                else:
                    try:
                        vecs = done.result()
                    except Exception as exc:
                        # Keep the vectors other batches already produced; the
                        # failure is re-raised below, as before.
                        if failure is None:
                            failure = exc
                    else:
                        rows = [(sid, hashes[sid], vec) for sid, vec in zip(chunk, vecs)]
                        if rows:
                            vectors.upsert(s, embedder.CONTRACT, rows)
                            embedded += len(rows)
                if stopped:
                    for future in in_flight:
                        future.cancel()
                elif failure is None:
                    submit_more()
                break

    if failure is not None:
        raise failure
    pruned = 0 if stopped or is_stopped() else vectors.prune(s)
    return {
        "adopted": len(hashes) - len(todo),
        "embedded": embedded,
        "pruned": pruned,
        "total": total,
    }


def wanted(s, root) -> tuple[dict[int, tuple[str, str]], dict[int, str], int]:
    """(id -> (title, text), id -> text_hash, symbol count) from the indexed revision's bytes."""
    texts: dict[int, tuple[str, str]] = {}
    hashes: dict[int, str] = {}
    sources: dict[str, bytes | None] = {}
    # Symbols and the file map must come from one snapshot: a commit between the two
    # reads would pair the new file digest with the old byte offsets.
    with store.read_view(s):
        rows = store.rows(
            s,
            "MATCH (sym:Symbol) RETURN sym.id, sym.file, sym.name_path, sym.signature, "
            "sym.start_byte, sym.end_byte ORDER BY sym.file, sym.start_byte",
        )
        files = store.file_map(s)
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
