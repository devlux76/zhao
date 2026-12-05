"""zhao.embed_worker against a real store and a local endpoint (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

import threading
from collections.abc import Iterator

import pytest

from tests.core.test_embed_index import index
from tests.core.test_embedder import Endpoint
from zhao import embed_index, embed_worker, embedder, store, vectors


@pytest.fixture
def endpoint() -> Iterator[Endpoint]:
    served = Endpoint()
    yield served
    served.server.shutdown()


def make_repo(tmp_path):
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    index(s, root, b"function a() { return 1 }\nfunction b() { return 2 }\n", ["a", "b"])
    return s, root


def test_poke_embeds_the_repo_in_the_background(tmp_path, endpoint) -> None:
    s, root = make_repo(tmp_path)
    worker = embed_worker.EmbedWorker(s, root, embedder.Embedder(endpoint.url, "embeddinggemma-2"))
    try:
        worker.poke()

        assert worker.wait_idle(10)
        assert vectors.counts(s, embedder.CONTRACT) == {"total": 2, "embedded": 2}
        assert worker.state()["last"]["result"]["embedded"] == 2
        assert worker.state()["running"] is False
    finally:
        worker.close()


def test_failing_endpoint_is_reported_and_the_worker_recovers(tmp_path, endpoint) -> None:
    s, root = make_repo(tmp_path)
    worker = embed_worker.EmbedWorker(s, root, embedder.Embedder(endpoint.url, "embeddinggemma-2"))
    try:
        endpoint.status = 503
        worker.poke()
        assert worker.wait_idle(10)

        assert worker.state()["last"]["error"]["code"] == "embedding_unavailable"
        assert worker._thread.is_alive()

        endpoint.status = 200
        worker.poke()
        assert worker.wait_idle(10)

        assert "error" not in worker.state()["last"]
        assert vectors.counts(s, embedder.CONTRACT) == {"total": 2, "embedded": 2}
    finally:
        worker.close()


def test_close_stops_the_thread(tmp_path, endpoint) -> None:
    s, root = make_repo(tmp_path)
    worker = embed_worker.EmbedWorker(s, root, embedder.Embedder(endpoint.url, "embeddinggemma-2"))

    worker.close()

    assert not worker._thread.is_alive()


def test_close_interrupts_a_slow_sync_between_batches(tmp_path, monkeypatch) -> None:
    """close() must stop after the in-flight batch, not run every remaining one (Q3)."""
    # Pin one call in flight so "the in-flight batch" is unambiguous; the parallel
    # stop path has its own coverage in test_embed_parallel.py.
    monkeypatch.setenv(embed_index.CONCURRENCY_ENV, "1")
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    names = [f"f{i}" for i in range(embedder.BATCH + 1)]
    source = b"".join(f"function {name}() {{ return 1 }}\n".encode() for name in names)
    index(s, root, source, names)

    class SlowFirstBatch:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.calls = 0

        def documents(self, items):
            self.calls += 1
            if self.calls == 1:
                self.started.set()
                self.release.wait(10)
            return [[1.0, 0.0, 0.0] for _ in items]

    slow = SlowFirstBatch()
    worker = embed_worker.EmbedWorker(s, root, slow)  # type: ignore[arg-type]
    try:
        worker.poke()
        assert slow.started.wait(10)
        closer = threading.Thread(target=worker.close)
        closer.start()
        assert worker._stop.wait(10)
        slow.release.set()
        closer.join(10)
        assert not closer.is_alive()
        assert slow.calls == 1
    finally:
        worker.close()


class BlockedEmbedder:
    """Holds one document call open until the test releases it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def documents(self, items):
        self.started.set()
        self.release.wait(10)
        return [[1.0, 0.0, 0.0] for _ in items]


def test_close_keeps_the_store_open_until_a_blocked_worker_exits(tmp_path) -> None:
    """A join timeout must not close the store under a live worker; the worker closes it (M2)."""
    s, root = make_repo(tmp_path)
    client = BlockedEmbedder()
    worker = embed_worker.EmbedWorker(s, root, client, close_timeout=0.1)  # type: ignore[arg-type]
    worker.poke()
    assert client.started.wait(10)

    assert worker.close() is False
    assert vectors.counts(s, embedder.CONTRACT) == {"total": 2, "embedded": 0}

    client.release.set()
    worker._thread.join(10)

    assert not worker._thread.is_alive()
    assert worker.state()["last"]["result"]["embedded"] == 0
    with pytest.raises(RuntimeError):
        store.rows(s, "MATCH (sym:Symbol) RETURN sym.id")
