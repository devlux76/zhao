"""zhao.embedder against a real local HTTP endpoint (spec vector-trail section 2)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from zhao import embedder


def unit(text: str, dims: int = embedder.DIMS) -> list[float]:
    """A deterministic unit vector for ``text``."""
    raw = [b - 127.5 for b in hashlib.shake_256(text.encode()).digest(dims)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


class Endpoint:
    """An OpenAI-compatible /v1/embeddings server whose answer a test can bend."""

    def __init__(self) -> None:
        self.model = "mlx-community--embeddinggemma-2-4bit"
        self.dims = embedder.DIMS
        self.scale = 1.0
        self.status = 200
        self.reverse = False
        self.requests: list[dict] = []
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                endpoint.requests.append(body)
                if endpoint.status != 200:
                    self.send_response(endpoint.status)
                    self.end_headers()
                    self.wfile.write(b"model not loaded")
                    return
                rows = [
                    {"index": i, "embedding": [x * endpoint.scale for x in unit(text, endpoint.dims)]}
                    for i, text in enumerate(body["input"])
                ]
                payload = {"model": endpoint.model, "data": rows[::-1] if endpoint.reverse else rows}
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def endpoint() -> Iterator[Endpoint]:
    served = Endpoint()
    yield served
    served.server.shutdown()


def test_documents_and_query_carry_the_task_prompts(endpoint: Endpoint) -> None:
    client = embedder.Embedder(endpoint.url, "embeddinggemma-2")
    docs = client.documents([("inline.ts/processEmphasis", "function processEmphasis() {}")])
    query = client.query("** renders as <em><em>")

    sent = [text for request in endpoint.requests for text in request["input"]]
    assert sent == [
        "title: inline.ts/processEmphasis | text: function processEmphasis() {}",
        "task: code retrieval | query: ** renders as <em><em>",
    ]
    assert docs == [unit(sent[0])]
    assert query == unit(sent[1])


def test_vectors_follow_input_order_whatever_the_server_order(endpoint: Endpoint) -> None:
    endpoint.reverse = True
    client = embedder.Embedder(endpoint.url, "embeddinggemma-2")
    items = [(f"f{i}", "x") for i in range(3)]
    assert client.documents(items) == [unit(f"title: f{i} | text: x") for i in range(3)]


def test_large_inputs_are_split_into_batches(endpoint: Endpoint) -> None:
    client = embedder.Embedder(endpoint.url, "embeddinggemma-2")
    vectors = client.documents([(f"s{i}", "body") for i in range(embedder.BATCH * 2 + 1)])
    assert len(vectors) == embedder.BATCH * 2 + 1
    assert [len(r["input"]) for r in endpoint.requests] == [embedder.BATCH, embedder.BATCH, 1]


def test_long_documents_are_cut_to_the_contract_input(endpoint: Endpoint) -> None:
    client = embedder.Embedder(endpoint.url, "embeddinggemma-2")
    client.documents([("big", "x" * (embedder.MAX_INPUT_CHARS * 2))])
    assert len(endpoint.requests[0]["input"][0]) == embedder.MAX_INPUT_CHARS


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("model", "nomic-embed-text", "not embeddinggemma-2"),
        ("dims", 384, "384 dims"),
        ("scale", 2.0, "norm"),
    ],
)
def test_contract_mismatch_is_refused(endpoint: Endpoint, field: str, value: object, fragment: str) -> None:
    setattr(endpoint, field, value)
    client = embedder.Embedder(endpoint.url, "embeddinggemma-2")
    with pytest.raises(embedder.EmbeddingError) as raised:
        client.query("q")
    assert raised.value.code == "embedding_contract"
    assert fragment in str(raised.value)


def test_http_error_is_unavailable_and_not_retried(endpoint: Endpoint) -> None:
    endpoint.status = 503
    client = embedder.Embedder(endpoint.url, "embeddinggemma-2")
    with pytest.raises(embedder.EmbeddingError) as raised:
        client.query("q")
    assert raised.value.code == "embedding_unavailable"
    assert "HTTP 503" in str(raised.value)
    assert len(endpoint.requests) == 1


def test_non_object_data_row_is_a_contract_error() -> None:
    """``data: [null]`` must not crash with AttributeError inside the client (Q5)."""
    with pytest.raises(embedder.EmbeddingError) as raised:
        embedder._validate({"model": "embeddinggemma-2", "data": [None]}, 1)
    assert raised.value.code == "embedding_contract"
    assert "not an object" in str(raised.value)


def test_non_numeric_vector_component_is_a_contract_error() -> None:
    body = {
        "model": "embeddinggemma-2",
        "data": [{"index": 0, "embedding": ["x"] * embedder.DIMS}],
    }
    with pytest.raises(embedder.EmbeddingError) as raised:
        embedder._validate(body, 1)
    assert raised.value.code == "embedding_contract"
    assert "non-numeric" in str(raised.value)


def test_query_uses_the_short_interactive_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(embedder.QUERY_TIMEOUT_ENV, raising=False)
    client = embedder.Embedder("http://127.0.0.1:1", "embeddinggemma-2")
    assert client.query_timeout == embedder.QUERY_TIMEOUT_DEFAULT

    seen: list[float | None] = []

    def fake_batch(inputs, timeout=None):
        seen.append(timeout)
        return [unit("q")]

    monkeypatch.setattr(client, "_batch", fake_batch)
    assert client.query("q") == unit("q")
    assert seen == [embedder.QUERY_TIMEOUT_DEFAULT]

    monkeypatch.setenv(embedder.QUERY_TIMEOUT_ENV, "1.25")
    assert embedder.Embedder("http://x", "m").query_timeout == 1.25


def test_from_env_is_none_without_an_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(embedder.URL_ENV, raising=False)
    assert embedder.from_env() is None
    monkeypatch.setenv(embedder.URL_ENV, "http://127.0.0.1:8000/")
    monkeypatch.setenv(embedder.MODEL_ENV, "mlx-community--embeddinggemma-2-4bit")
    client = embedder.from_env()
    assert client is not None
    assert (client.url, client.model) == ("http://127.0.0.1:8000", "mlx-community--embeddinggemma-2-4bit")


@pytest.mark.skipif(not os.environ.get(embedder.URL_ENV), reason="set ZHAO_EMBED_URL for the live endpoint")
def test_live_endpoint_meets_the_contract_and_ranks_code() -> None:
    client = embedder.from_env()
    assert client is not None
    assert client.check()["dims"] == embedder.DIMS
    query = client.query("emphasis renders as nested <em> instead of <strong> for ** delimiters")
    docs = client.documents(
        [
            ("processEmphasis", "const strong = closer.numdelims >= 2 && opener.numdelims >= 2"),
            ("escapeHtml", "return text.replace(/&/g, '&amp;').replace(/</g, '&lt;')"),
        ]
    )
    scores = [sum(a * b for a, b in zip(query, doc)) for doc in docs]
    assert scores[0] > scores[1]
