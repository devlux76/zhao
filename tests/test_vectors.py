"""vectors (Qdrant local mode) smoke tests — docs/specs/m0-tests.md §6.

Covers: upsert + search, auto collection creation, nearest-first ordering,
length-mismatch guard. QdrantClient(path=...) local mode only — no server,
no network; store under tmp_path.
"""

import pytest

from glyphon.spike.vectors import open_vectors, search_vectors, upsert_vectors


def test_upsert_and_search(tmp_db):
    store = open_vectors(tmp_db)
    upsert_vectors(
        store,
        "smoke",
        ids=[0, 1, 2],
        vectors=[[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]],
    )
    results = search_vectors(store, "smoke", query=[0.0, 1.0], k=1)

    assert len(results) == 1
    top_id, top_score = results[0]
    assert top_id == 1
    assert isinstance(top_score, float)


def test_collection_auto_created(tmp_db):
    store = open_vectors(tmp_db)
    # collection does not exist yet; first upsert must create it
    upsert_vectors(store, "fresh", ids=[7], vectors=[[0.5, 0.5]])
    results = search_vectors(store, "fresh", query=[0.5, 0.5], k=1)

    assert len(results) == 1
    assert results[0][0] == 7


def test_ordering_nearest_first(tmp_db):
    store = open_vectors(tmp_db)
    upsert_vectors(
        store,
        "ordered",
        ids=[0, 1, 2],
        vectors=[[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0]],
    )
    results = search_vectors(store, "ordered", query=[1.0, 0.0], k=3)

    assert [pid for pid, _ in results] == [0, 1, 2]
    scores = [score for _, score in results]
    assert scores == sorted(scores, reverse=True)


def test_length_mismatch_raises(tmp_db):
    store = open_vectors(tmp_db)
    # 2 ids but 1 vector: must raise BEFORE any store mutation (no zip
    # truncation). The collection does not exist yet and must stay absent.
    with pytest.raises(ValueError):
        upsert_vectors(store, "mismatch", ids=[1, 2], vectors=[[1.0, 0.0]])
    assert not store.collection_exists("mismatch")
