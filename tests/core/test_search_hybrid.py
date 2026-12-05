"""nav.search hybrid mode: name hits fused with embedding hits (reciprocal rank fusion)."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator

import pytest

from tests.core.test_embed_index import index
from tests.core.test_embedder import Endpoint
from zhao import embed_worker, embedder, nav, store


@pytest.fixture
def endpoint() -> Iterator[Endpoint]:
    served = Endpoint()
    yield served
    served.server.shutdown()


def make_repo(tmp_path, endpoint: Endpoint, *, embed: bool):
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    index(
        s,
        root,
        b"function parse_config() { return 1 }\nfunction render_view() { return 2 }\n",
        ["parse_config", "render_view"],
    )
    worker = None
    if embed:
        worker = embed_worker.EmbedWorker(s, root, embedder.Embedder(endpoint.url, "embeddinggemma-2"))
        worker.poke()
        assert worker.wait_idle(10)
    repo = nav.Repo(store=s, root=root, store_path=tmp_path / "g", journal_path=tmp_path / "j.json", embed=worker)
    return repo, worker


def test_plain_language_query_adds_vector_hits(tmp_path, endpoint) -> None:
    repo, worker = make_repo(tmp_path, endpoint, embed=True)
    try:
        hits = nav.search(repo, "read the configuration from disk")

        assert any(hit["source"] in {"vector", "both"} for hit in hits)
        assert {hit["source"] for hit in hits} <= {"name", "vector", "both"}
        assert all("distance" in hit for hit in hits if hit["source"] != "name")
    finally:
        worker.close()


def test_single_identifier_makes_no_embedder_call(tmp_path, endpoint) -> None:
    repo, worker = make_repo(tmp_path, endpoint, embed=True)
    try:
        before = len(endpoint.requests)

        hits = nav.search(repo, "parse_config")

        assert len(endpoint.requests) == before
        assert hits
        assert all("source" not in hit for hit in hits)
    finally:
        worker.close()


@pytest.mark.parametrize(
    ("query", "semantic"),
    [("foo*", False), ("parse_config*", False), ("parse the header", True), ("foo bar*", True)],
)
def test_prefix_query_stays_name_only(query: str, semantic: bool) -> None:
    assert nav._semantic_query(query) is semantic


def test_embedding_failure_returns_name_hits(tmp_path, endpoint) -> None:
    repo, worker = make_repo(tmp_path, endpoint, embed=True)
    try:
        name_only = nav.search(dataclasses.replace(repo, embed=None), "parse_config reads files")
        endpoint.status = 503

        hits = nav.search(repo, "parse_config reads files")

        assert [hit["id"] for hit in hits] == [hit["id"] for hit in name_only]
        assert all("source" not in hit for hit in hits)
    finally:
        worker.close()


def test_without_embedder_no_hit_is_tagged(tmp_path, endpoint) -> None:
    repo, _ = make_repo(tmp_path, endpoint, embed=False)

    hits = nav.search(repo, "read the configuration from disk")

    assert all("source" not in hit for hit in hits)
    assert endpoint.requests == []
