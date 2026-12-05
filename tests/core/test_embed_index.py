"""zhao.embed_index against a real store and a local endpoint (docs/specs/vector-trail.md section 4)."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator

import pytest

from tests.core.test_embedder import Endpoint
from zhao import embed_index, embedder, store
from zhao.sdk import ExtractedSymbol


@pytest.fixture
def endpoint() -> Iterator[Endpoint]:
    served = Endpoint()
    yield served
    served.server.shutdown()


def index(s, root, source: bytes, names: list[str]) -> None:
    """Write ``source`` to a.ts under ``root`` and index each ``function <name>`` in it."""
    (root / "a.ts").write_bytes(source)
    syms = []
    for name in names:
        start = source.index(f"function {name}".encode())
        end = source.index(b"}", start) + 1
        syms.append(ExtractedSymbol(name, "function", start, end, start, end))
    sha = hashlib.sha256(source).hexdigest()
    store.remember_source(source)
    store.replace_file(s, "a.ts", "toy", sha, 1, syms, [], [], lambda p, r: None, lambda m: None)


def client(endpoint: Endpoint) -> embedder.Embedder:
    return embedder.Embedder(endpoint.url, "embeddinggemma-2")


def test_first_sync_embeds_everything_and_second_embeds_nothing(tmp_path, endpoint) -> None:
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    index(s, root, b"function a() { return 1 }\nfunction b() { return 2 }\n", ["a", "b"])

    first = embed_index.sync(s, root, client(endpoint))
    sent = [text for request in endpoint.requests for text in request["input"]]
    second = embed_index.sync(s, root, client(endpoint))

    assert first == {"adopted": 0, "embedded": 2, "pruned": 0, "total": 2}
    assert len(sent) == 2
    assert second == {"adopted": 2, "embedded": 0, "pruned": 0, "total": 2}
    assert len(endpoint.requests) == 1


def test_editing_one_body_reembeds_only_that_definition(tmp_path, endpoint) -> None:
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    index(s, root, b"function a() { return 1 }\nfunction b() { return 2 }\n", ["a", "b"])
    embed_index.sync(s, root, client(endpoint))
    endpoint.requests.clear()

    index(s, root, b"function a() { return 1 }\nfunction b() { return 9 }\n", ["a", "b"])
    result = embed_index.sync(s, root, client(endpoint))

    sent = [text for request in endpoint.requests for text in request["input"]]
    assert result == {"adopted": 1, "embedded": 1, "pruned": 0, "total": 2}
    assert len(sent) == 1
    assert "return 9" in sent[0]


def test_moved_definitions_are_adopted_not_reembedded(tmp_path, endpoint) -> None:
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    index(s, root, b"function a() { return 1 }\nfunction b() { return 2 }\n", ["a", "b"])
    embed_index.sync(s, root, client(endpoint))
    endpoint.requests.clear()

    index(s, root, b"\nfunction a() { return 1 }\nfunction b() { return 2 }\n", ["a", "b"])
    result = embed_index.sync(s, root, client(endpoint))

    assert result == {"adopted": 2, "embedded": 0, "pruned": 2, "total": 2}
    assert endpoint.requests == []


def test_sent_text_carries_the_file_and_name_header(tmp_path, endpoint) -> None:
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    index(s, root, b"function a() { return 1 }\n", ["a"])

    embed_index.sync(s, root, client(endpoint))

    sent = endpoint.requests[0]["input"][0]
    assert sent.startswith("title: a.ts:a | text: a.ts a\n")


def test_sync_slices_the_indexed_revision_not_a_changed_live_file(tmp_path, endpoint) -> None:
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    original = b"function a() { return 1 }\n"
    index(s, root, original, ["a"])
    # Change the file on disk without reindexing: the stored offsets still refer
    # to `original`, so reading the live bytes would embed the comment instead.
    (root / "a.ts").write_bytes(b"// comment above\n" + original)

    embed_index.sync(s, root, client(endpoint))

    sent = [text for request in endpoint.requests for text in request["input"]]
    assert len(sent) == 1
    assert "comment above" not in sent[0]
    assert "return 1" in sent[0]


def test_wanted_reads_symbols_and_file_map_from_one_revision(tmp_path, monkeypatch) -> None:
    """A commit between the Symbol read and the file-map read must not shift the slices (M1)."""
    s, _ = store.open_store(tmp_path / "g")
    root = tmp_path / "repo"
    root.mkdir()
    old = b"function a() { return 1 }\nfunction b() { return 2 }\n"
    new = b"function a() { return 1000000000000000 }\nfunction b() { return 2 }\n"
    index(s, root, old, ["a", "b"])
    real_file_map = store.file_map

    def commit_before_file_map(graph):
        writer = threading.Thread(target=index, args=(s, root, new, ["a", "b"]))
        writer.start()
        writer.join(10)
        return real_file_map(graph)

    monkeypatch.setattr(store, "file_map", commit_before_file_map)
    texts, _, _ = embed_index.wanted(s, root)

    bodies = {"a": "function a() { return 1 }", "b": "function b() { return 2 }"}
    assert len(texts) == 2
    for title, text in texts.values():
        assert text.endswith(bodies[title.split(":", 1)[1]])
