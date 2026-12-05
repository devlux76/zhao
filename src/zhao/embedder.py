"""EmbeddingGemma2 client over an OpenAI-compatible ``/v1/embeddings`` endpoint.

Spec: docs/specs/vector-trail.md section 2. Stdlib only. Servers add no task
prompts, so this client does: documents as ``title: ... | text: ...`` and
queries as ``task: code retrieval | query: ...``. Every response is checked
against the fixed contract (model family, 768 dims, unit norm) before a vector
leaves this module; a mismatch is an ``embedding_contract`` error, never a
silently degraded vector.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request

CONTRACT = "embeddinggemma-2/768/v1"
DIMS = 768
MODEL_FAMILY = "embeddinggemma-2"
URL_ENV = "ZHAO_EMBED_URL"
MODEL_ENV = "ZHAO_EMBED_MODEL"
QUERY_TIMEOUT_ENV = "ZHAO_EMBED_QUERY_TIMEOUT"
QUERY_TIMEOUT_DEFAULT = 5.0
# The contract's 8K-token input, approximated at 4 chars per token until a
# tokenizer is wired; servers may accept far more and must not be relied on.
MAX_INPUT_CHARS = 8192 * 4
BATCH = 32
_NORM_TOLERANCE = 1e-3
_RETRY_DELAYS = (0.5, 1.0, 2.0)


def _query_timeout_default() -> float:
    """Interactive queries wait briefly; the background worker keeps ``timeout``."""
    raw = os.environ.get(QUERY_TIMEOUT_ENV, "").strip()
    try:
        return float(raw) if raw else QUERY_TIMEOUT_DEFAULT
    except ValueError:
        return QUERY_TIMEOUT_DEFAULT


class EmbeddingError(Exception):
    """``code`` is ``embedding_contract`` or ``embedding_unavailable``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Embedder:
    """One configured endpoint. Thread-safe: it holds no mutable state."""

    def __init__(
        self, url: str, model: str, *, timeout: float = 120.0,
        query_timeout: float | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.query_timeout = (
            query_timeout if query_timeout is not None else _query_timeout_default()
        )

    def documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        """Vectors for ``(title, text)`` definitions, in input order."""
        inputs = [f"title: {title} | text: {text}"[:MAX_INPUT_CHARS] for title, text in items]
        return self._embed(inputs)

    def query(self, text: str) -> list[float]:
        """The vector for a retrieval query (short interactive timeout)."""
        return self._embed(
            [f"task: code retrieval | query: {text}"[:MAX_INPUT_CHARS]],
            timeout=self.query_timeout,
        )[0]

    def check(self) -> dict[str, object]:
        """Embed one probe and report the contract; raises on any mismatch."""
        self.query("contract probe")
        return {"url": self.url, "model": self.model, "contract": CONTRACT, "dims": DIMS}

    def _embed(self, inputs: list[str], *, timeout: float | None = None) -> list[list[float]]:
        return [
            vector
            for start in range(0, len(inputs), BATCH)
            for vector in self._batch(inputs[start : start + BATCH], timeout)
        ]

    def _batch(
        self, inputs: list[str], timeout: float | None = None
    ) -> list[list[float]]:
        body = self._post({"model": self.model, "input": inputs}, timeout)
        return _validate(body, len(inputs))

    def _post(self, payload: dict[str, object], timeout: float | None = None) -> object:
        request = urllib.request.Request(
            f"{self.url}/v1/embeddings",
            data=json.dumps(payload).encode(),
            headers={"content-type": "application/json"},
        )
        # Retry only connection failures: an HTTP error is the server's answer.
        for delay in (*_RETRY_DELAYS, None):
            try:
                with urllib.request.urlopen(
                    request, timeout=self.timeout if timeout is None else timeout
                ) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as exc:
                detail = exc.read()[:300].decode(errors="replace")
                raise EmbeddingError(
                    "embedding_unavailable", f"{self.url} answered HTTP {exc.code}: {detail}"
                ) from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if delay is None:
                    raise EmbeddingError(
                        "embedding_unavailable", f"{self.url} unreachable: {exc}"
                    ) from exc
                time.sleep(delay)
            except json.JSONDecodeError as exc:
                raise EmbeddingError("embedding_contract", f"{self.url} returned non-JSON") from exc
        raise AssertionError("unreachable")


def from_env() -> Embedder | None:
    """The endpoint in ``ZHAO_EMBED_URL``; ``None`` means graph-only mode."""
    url = os.environ.get(URL_ENV, "").strip()
    if not url:
        return None
    return Embedder(url, os.environ.get(MODEL_ENV, "").strip() or MODEL_FAMILY)


def _validate(body: object, count: int) -> list[list[float]]:
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise EmbeddingError("embedding_contract", "response has no data list")
    model = str(body.get("model", "")).lower().replace("_", "-")
    if MODEL_FAMILY not in model:
        raise EmbeddingError(
            "embedding_contract", f"endpoint served {body.get('model')!r}, not {MODEL_FAMILY}"
        )
    data = body["data"]
    for row in data:
        if not isinstance(row, dict):
            raise EmbeddingError(
                "embedding_contract",
                f"response data row is {type(row).__name__}, not an object",
            )
    rows = sorted(data, key=_row_index)
    if len(rows) != count:
        raise EmbeddingError("embedding_contract", f"asked for {count} vectors, got {len(rows)}")
    return [_vector(row.get("embedding")) for row in rows]


def _row_index(row: dict[str, object]) -> int:
    value = row.get("index", 0)
    return value if isinstance(value, int) else 0


def _vector(raw: object) -> list[float]:
    if not isinstance(raw, list) or len(raw) != DIMS:
        size = len(raw) if isinstance(raw, list) else type(raw).__name__
        raise EmbeddingError("embedding_contract", f"vector has {size} dims, contract is {DIMS}")
    try:
        vector = [float(x) for x in raw]
    except (TypeError, ValueError):
        raise EmbeddingError(
            "embedding_contract", "vector contains a non-numeric component"
        ) from None
    norm = math.sqrt(sum(x * x for x in vector))
    if abs(norm - 1.0) > _NORM_TOLERANCE:
        raise EmbeddingError("embedding_contract", f"vector norm {norm:.4f} is not 1")
    return vector
