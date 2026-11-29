"""Elixir extraction stamp and stale-range invalidation (bug 914582b review).

The indexer skips a file whose content hash matches the stored one, so an
index built before an extraction change keeps the old offsets. Each store
records the Elixir extraction version it was written with; a store stamped
with an older version clears every Elixir content hash once, so the next
index re-extracts those files. Bump ``ELIXIR_EXTRACT_STAMP`` whenever the
Elixir pack's extracted offsets change.
"""

from __future__ import annotations

# 8: ExUnit test symbols + body attribution (issue #43);
# 7: plug callbacks + router route symbols (461bea1);
# 6: repeated attributes are separate occurrences (bug b9a3f8b);
# 5: dispatch refs (7c53251); 4: module refs (2504510); 3: offsets+status.
ELIXIR_EXTRACT_STAMP = "8"


def _values(g, query: str, params: dict | None = None) -> list[list]:
    result = g.conn.execute(query, params or {})
    out = []
    while result.has_next():
        out.append(result.get_next())
    return out


def _ensure_body_status(g) -> None:
    """Add Symbol.body_status to stores made before the column existed (the
    ALTER pattern of File.size). Pre-column non-Elixir offsets were always
    valid, so they read 'ok'; Elixir rows stay NULL (unknown) until the stamp
    below re-extracts them, and writers refuse NULL. The backfill runs on
    every open (not only after a successful ALTER): a process killed between
    the two statements must not leave non-Elixir rows NULL forever. Current
    writers always set the status, so only legacy rows match."""
    try:
        g.conn.execute("ALTER TABLE Symbol ADD body_status STRING")
    except Exception as exc:
        if "already has property" not in str(exc):
            raise
    g.conn.execute(
        "MATCH (f:File)-[:DEFINES]->(s:Symbol) WHERE f.lang <> 'elixir' "
        "AND s.body_status IS NULL SET s.body_status = 'ok'"
    )


def invalidate_stale_elixir(g) -> None:
    """Clear Elixir content hashes that cannot be trusted (idempotent)."""
    g.conn.execute(
        "CREATE NODE TABLE IF NOT EXISTS Meta(k STRING, v STRING, PRIMARY KEY(k))"
    )
    _ensure_body_status(g)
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
