"""M0 spike vectors: Qdrant local-mode smoke — upsert and nearest-first search.

Contract: docs/specs/m0.md §4. In-process local mode only (QdrantClient
path=...), no server, no network. The collection is auto-created on first
upsert with the dimension inferred from the first vector. Scores are
cosine similarity: HIGHER = closer, results nearest-first.

qdrant-client 1.20 removed client.search; query_points is the API.
"""

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

VecStore = QdrantClient


def open_vectors(path: str) -> VecStore:
    """Open a local-mode (in-process) Qdrant store at path."""
    return QdrantClient(path=path)


def upsert_vectors(
    store: VecStore, collection: str, ids: list[int], vectors: list[list[float]]
) -> None:
    """Upsert points, creating the collection on first use (dim inferred).

    Raises ValueError if len(ids) != len(vectors), checked before any store
    mutation (no silent zip truncation).
    """
    if len(ids) != len(vectors):
        raise ValueError(
            f"upsert_vectors: {len(ids)} ids but {len(vectors)} vectors"
        )
    if not ids:
        return
    if not store.collection_exists(collection):
        store.create_collection(
            collection,
            vectors_config=VectorParams(
                size=len(vectors[0]), distance=Distance.COSINE
            ),
        )
    store.upsert(
        collection,
        points=[PointStruct(id=i, vector=v) for i, v in zip(ids, vectors)],
    )


def search_vectors(
    store: VecStore, collection: str, query: list[float], k: int
) -> list[tuple[int, float]]:
    """Return (id, score) nearest-first; higher score = closer (cosine)."""
    response = store.query_points(collection, query=query, limit=k)
    results = [(point.id, point.score) for point in response.points]
    return sorted(results, key=lambda pair: pair[1], reverse=True)
