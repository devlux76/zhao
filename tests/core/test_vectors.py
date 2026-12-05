"""zhao.vectors on a real Ladybug store (docs/specs/vector-trail.md section 3)."""

from __future__ import annotations

import hashlib
import math

from zhao import store, vectors
from zhao.sdk import ExtractedSymbol

C = "embeddinggemma-2/768/v1"


def unit(seed: str) -> list[float]:
    raw = [b - 127.5 for b in hashlib.shake_256(seed.encode()).digest(store.EMBED_DIMS)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


def near(seed: str, weight: float = 0.9) -> list[float]:
    """A unit vector close to ``unit(seed)``."""
    mixed = [weight * a + (1 - weight) * b for a, b in zip(unit(seed), unit(seed + "~"))]
    norm = math.sqrt(sum(x * x for x in mixed))
    return [x / norm for x in mixed]


def put(s, path: str, names: list[str], offset: int = 0) -> dict[str, int]:
    """Index ``names`` as functions in ``path``; returns name -> symbol id."""
    syms = [
        ExtractedSymbol(n, "function", offset + i * 10, offset + i * 10 + 9, offset + i * 10 + 5, offset + i * 10 + 9)
        for i, n in enumerate(names)
    ]
    store.replace_file(s, path, "toy", "sha-" + path, 1, syms, [], [], lambda p, r: None, lambda m: None)
    return {sym.name_path: store.symbol_id(path, sym) for sym in syms}


def test_nearest_finds_the_closest_live_definition(tmp_path) -> None:
    s, _ = store.open_store(tmp_path / "g")
    ids = put(s, "a.ts", ["processEmphasis", "escapeHtml", "isThematicBreak"])
    vectors.upsert(s, C, [(sid, name, unit(name)) for name, sid in ids.items()])

    hits = vectors.nearest(s, C, near("processEmphasis"), 2)

    assert [sid for sid, _ in hits][0] == ids["processEmphasis"]
    assert len(hits) == 2 and hits[0][1] < hits[1][1]


def test_nearest_skips_other_contracts_and_deleted_definitions(tmp_path) -> None:
    s, _ = store.open_store(tmp_path / "g")
    ids = put(s, "a.ts", ["keep", "other"])
    gone = put(s, "b.ts", ["gone"])
    vectors.upsert(s, C, [(ids["keep"], "k", unit("keep")), (gone["gone"], "g", unit("target"))])
    vectors.upsert(s, "older/v0", [(ids["other"], "o", unit("target"))])
    store.remove_file(s, "b.ts")

    assert [sid for sid, _ in vectors.nearest(s, C, unit("target"), 5)] == [ids["keep"]]


def test_adopt_reuses_vectors_of_moved_definitions(tmp_path) -> None:
    s, _ = store.open_store(tmp_path / "g")
    before = put(s, "a.ts", ["f", "g"])
    vectors.upsert(s, C, [(before["f"], "hash-f", unit("f")), (before["g"], "hash-g", unit("g"))])
    # A line inserted above both definitions moves them: new ids, same text.
    after = put(s, "a.ts", ["f", "g", "h"], offset=100)

    todo = vectors.adopt(s, C, {after["f"]: "hash-f", after["g"]: "hash-g-edited", after["h"]: "hash-h"})

    assert sorted(todo) == sorted([after["g"], after["h"]])
    assert vectors.nearest(s, C, unit("f"), 1)[0][0] == after["f"]
    assert vectors.adopt(s, C, {after["f"]: "hash-f"}) == []


def test_index_write_deletes_vectors_of_removed_definitions(tmp_path) -> None:
    s, _ = store.open_store(tmp_path / "g")
    ids = put(s, "a.ts", ["keep", "gone"])
    vectors.upsert(s, C, [(sid, name, unit(name)) for name, sid in ids.items()])
    assert vectors.counts(s, C) == {"total": 2, "embedded": 2}

    kept = put(s, "a.ts", ["keep"])

    assert kept["keep"] == ids["keep"]
    assert vectors.counts(s, C) == {"total": 1, "embedded": 1}
    assert [sid for sid, _ in vectors.nearest(s, C, unit("gone"), 5)] == [ids["keep"]]


def test_remove_file_deletes_its_vectors(tmp_path) -> None:
    s, _ = store.open_store(tmp_path / "g")
    ids = put(s, "a.ts", ["f", "g"])
    vectors.upsert(s, C, [(sid, name, unit(name)) for name, sid in ids.items()])

    store.remove_file(s, "a.ts")

    assert vectors.counts(s, C) == {"total": 0, "embedded": 0}


def test_counts_and_prune(tmp_path) -> None:
    s, _ = store.open_store(tmp_path / "g")
    ids = put(s, "a.ts", ["a", "b", "c"])
    vectors.upsert(s, C, [(ids["a"], "a", unit("a")), (ids["b"], "b", unit("b"))])
    assert vectors.counts(s, C) == {"total": 3, "embedded": 2}
    # `current` compares the stored text hash, so a stale vector is visible.
    assert vectors.counts(
        s, C, expected={ids["a"]: "a", ids["b"]: "stale", ids["c"]: "c"}
    ) == {"total": 3, "embedded": 2, "current": 1}

    # Rewriting the file deletes the vectors of the definitions it drops.
    put(s, "a.ts", ["c"])
    assert vectors.counts(s, C) == {"total": 1, "embedded": 0}
    # ``prune`` remains the backstop for a vector orphaned some other way (a
    # store written before eager deletion, or an interrupted sync).
    vectors.upsert(s, C, [(2**62, "ghost", unit("ghost"))])
    assert vectors.prune(s) == 1
    assert vectors.counts(s, C) == {"total": 1, "embedded": 0}


def test_vectors_survive_reopen_and_read_views(tmp_path) -> None:
    s, _ = store.open_store(tmp_path / "g")
    ids = put(s, "a.ts", ["alpha", "beta"])
    vectors.upsert(s, C, [(sid, n, unit(n)) for n, sid in ids.items()])
    store.close_store(s)

    s, rebuilt = store.open_store(tmp_path / "g")
    assert rebuilt is None
    with store.read_view(s):
        assert vectors.nearest(s, C, near("beta"), 1)[0][0] == ids["beta"]
