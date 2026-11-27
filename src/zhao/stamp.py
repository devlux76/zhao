"""Elixir extraction stamp and stale-range invalidation (bug 914582b review).

The indexer skips a file whose content hash matches the stored one, so an
index built before an extraction change keeps the old offsets. Each store
records the Elixir extraction version it was written with; a store stamped
with an older version clears every Elixir content hash once, so the next
index re-extracts those files. Bump ``ELIXIR_EXTRACT_STAMP`` whenever the
Elixir pack's extracted offsets change.
"""

from __future__ import annotations

ELIXIR_EXTRACT_STAMP = "2"  # 2: do-block body = first..last statement; sentinels


def _values(g, query: str, params: dict | None = None) -> list[list]:
    result = g.conn.execute(query, params or {})
    out = []
    while result.has_next():
        out.append(result.get_next())
    return out


def invalidate_stale_elixir(g) -> None:
    """Clear Elixir content hashes that cannot be trusted (idempotent)."""
    g.conn.execute(
        "CREATE NODE TABLE IF NOT EXISTS Meta(k STRING, v STRING, PRIMARY KEY(k))"
    )
    # Invalidate pre-7730be8 Elixir ranges that escaped their defining block.
    g.conn.execute(
        "MATCH (f:File)-[:DEFINES]->(m:Symbol), (f)-[:DEFINES]->(s:Symbol) "
        "WHERE f.lang = 'elixir' AND f.sha256 <> '' AND m.kind = 'module' "
        "AND s.name_path STARTS WITH (m.name_path + '/') AND m.start_byte < s.start_byte "
        "AND s.start_byte < m.end_byte AND m.end_byte < s.end_byte SET f.sha256 = ''"
    )
    stamped = _values(g, "MATCH (m:Meta {k: 'elixir_extract'}) RETURN m.v")
    if stamped and stamped[0][0] == ELIXIR_EXTRACT_STAMP:
        return
    g.conn.execute("MATCH (f:File) WHERE f.lang = 'elixir' SET f.sha256 = ''")
    if stamped:
        g.conn.execute(
            "MATCH (m:Meta {k: 'elixir_extract'}) SET m.v = $v",
            {"v": ELIXIR_EXTRACT_STAMP},
        )
    else:
        g.conn.execute(
            "CREATE (m:Meta {k: 'elixir_extract', v: $v})",
            {"v": ELIXIR_EXTRACT_STAMP},
        )
