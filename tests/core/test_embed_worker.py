"""zhao.embed_worker against a real store and a local endpoint (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.core.test_embed_index import index
from tests.core.test_embedder import Endpoint
from zhao import embed_worker, embedder, store, vectors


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
