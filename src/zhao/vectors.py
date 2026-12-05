"""Vectors in Ladybug: one ``Embedding`` row per definition (docs/specs/vector-trail.md section 3).

The table and its HNSW cosine index are created with the store schema. Rows are
keyed by ``Symbol.id``; a vector hit is therefore a graph node, and a search can
continue into the graph in the same query. Symbol ids include the definition's
start byte, so an edit above a definition changes its id: ``adopt`` reuses a
stored vector whose text hash matches before anything is sent to the embedder.
"""

from __future__ import annotations

from zhao import store
from zhao.store import GraphStore

# Over-fetch so rows for another contract or a deleted symbol cannot crowd out k hits.
_OVERFETCH = 4


def upsert(s: GraphStore, contract: str, items: list[tuple[int, str, list[float]]]) -> None:
    """Store ``(symbol_id, text_hash, vector)`` rows, replacing any for the same symbol."""
    with store.write_tx(s):
        conn = store.current_conn(s)
        for symbol_id, text_hash, vector in items:
            conn.execute(
                "MERGE (e:Embedding {symbol_id: $id}) "
                "SET e.contract = $contract, e.text_hash = $hash, e.vec = $vec",
                {"id": symbol_id, "contract": contract, "hash": text_hash, "vec": vector},
            )


def delete(s: GraphStore, symbol_ids: list[int]) -> None:
    with store.write_tx(s):
        store.current_conn(s).execute(
            "MATCH (e:Embedding) WHERE e.symbol_id IN $ids DELETE e", {"ids": symbol_ids}
        )


def adopt(s: GraphStore, contract: str, wanted: dict[int, str]) -> list[int]:
    """Bring ``{symbol_id: text_hash}`` up to date without the embedder where possible.

    A symbol whose row already has this hash is current. One without, whose hash is
    stored under another symbol id (a definition that moved), gets a copy of that
    vector. Returns the ids that still need embedding.
    """
    if not wanted:
        return []
    ids = list(wanted)
    current = {
        sid
        for sid, text_hash in store.rows(
            s,
            "MATCH (e:Embedding) WHERE e.symbol_id IN $ids AND e.contract = $c "
            "RETURN e.symbol_id, e.text_hash",
            {"ids": ids, "c": contract},
        )
        if wanted.get(sid) == text_hash
    }
    missing = {sid: h for sid, h in wanted.items() if sid not in current}
    if not missing:
        return []
    donors = {
        text_hash: vec
        for text_hash, vec in store.rows(
            s,
            "MATCH (e:Embedding) WHERE e.text_hash IN $hashes AND e.contract = $c "
            "RETURN e.text_hash, e.vec",
            {"hashes": sorted(set(missing.values())), "c": contract},
        )
    }
    copies = [(sid, h, donors[h]) for sid, h in missing.items() if h in donors]
    if copies:
        upsert(s, contract, copies)
    return [sid for sid, h in missing.items() if h not in donors]


def nearest(s: GraphStore, contract: str, vector: list[float], k: int) -> list[tuple[int, float]]:
    """``(symbol_id, cosine distance)`` of the ``k`` nearest live definitions, nearest first."""
    if k <= 0:
        return []
    hits = store.rows(
        s,
        f"CALL QUERY_VECTOR_INDEX('Embedding', '{store.VECTOR_INDEX}', $vec, $fetch) "
        "WITH node, distance WHERE node.contract = $c "
        "MATCH (sym:Symbol) WHERE sym.id = node.symbol_id "
        "RETURN sym.id, distance ORDER BY distance LIMIT $k",
        {"vec": vector, "fetch": k * _OVERFETCH, "c": contract, "k": k},
    )
    return [(int(sid), float(distance)) for sid, distance in hits]


def counts(
    s: GraphStore, contract: str, *, expected: dict[int, str] | None = None
) -> dict[str, int]:
    """Definitions in the graph and how many have a vector under ``contract``.

    With ``expected`` (``symbol_id -> current text hash``), ``current`` counts the
    vectors whose stored hash still matches, so a lagging worker is visible.
    """
    total = store.rows(s, "MATCH (sym:Symbol) RETURN count(sym)")[0][0]
    embedded = store.rows(
        s,
        "MATCH (e:Embedding), (sym:Symbol) WHERE e.contract = $c AND sym.id = e.symbol_id "
        "RETURN count(e)",
        {"c": contract},
    )[0][0]
    result = {"total": int(total), "embedded": int(embedded)}
    if expected is not None:
        stored = {
            int(sid): text_hash
            for sid, text_hash in store.rows(
                s,
                "MATCH (e:Embedding) WHERE e.contract = $c AND e.symbol_id IN $ids "
                "RETURN e.symbol_id, e.text_hash",
                {"ids": list(expected), "c": contract},
            )
        }
        result["current"] = sum(
            1 for sid, text_hash in expected.items() if stored.get(sid) == text_hash
        )
    return result


def prune(s: GraphStore) -> int:
    """Delete vectors whose definition is gone; returns how many."""
    with store.write_tx(s):
        conn = store.current_conn(s)
        orphans = [
            row[0]
            for row in store.rows(
                s,
                "MATCH (e:Embedding) OPTIONAL MATCH (sym:Symbol) WHERE sym.id = e.symbol_id "
                "WITH e, sym WHERE sym IS NULL RETURN e.symbol_id",
            )
        ]
        if orphans:
            conn.execute("MATCH (e:Embedding) WHERE e.symbol_id IN $ids DELETE e", {"ids": orphans})
    return len(orphans)
