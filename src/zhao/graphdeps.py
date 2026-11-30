"""Import-graph dependency repair shared by incremental and targeted indexing.

Sits between ``zhao.resolver`` and ``zhao.indexer`` in the v2 DAG: it imports
only ``zhao.plugins``, ``zhao.resolver``, and ``zhao.store``.
"""

from __future__ import annotations

import json
from typing import Iterable

from zhao.plugins import PackRegistry
from zhao.resolver import imports_mapper_for
from zhao.store import GraphStore, rows


def reverse_importers(store: GraphStore, seeds: Iterable[str]) -> set[str]:
    """Cycle-safe transitive reverse ``IMPORTS`` closure of ``seeds``."""
    start = {p for p in seeds if p}
    seen = set(start)
    frontier = set(start)
    while frontier:
        nxt = {
            r[0]
            for r in rows(
                store,
                "MATCH (a:File)-[:IMPORTS]->(b:File) WHERE b.path IN $fs RETURN a.path",
                {"fs": sorted(frontier)},
            )
        }
        frontier = nxt - seen
        seen |= frontier
    return seen - start


def repair_imports(store: GraphStore, reg: PackRegistry) -> set[str]:
    """Recompute ``IMPORTS`` edges from persisted module specifiers (no disk reads).

    Returns only the sources whose stored import mapping actually changed, so
    callers can seed re-resolution without touching unrelated files.
    """
    changed: set[str] = set()
    for path, _lang, raw in rows(
        store, "MATCH (f:File) RETURN f.path, f.lang, f.imports_json"
    ):
        if not raw:
            continue
        try:
            modules = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(modules, list) or not modules:
            continue
        mapper = imports_mapper_for(store, path, reg)
        want = {t for t in (mapper(str(m)) for m in modules) if t is not None}
        have = {
            r[0]
            for r in rows(
                store,
                "MATCH (a:File {path: $p})-[:IMPORTS]->(b:File) RETURN b.path",
                {"p": path},
            )
        }
        add, drop = want - have, have - want
        if not add and not drop:
            continue
        with store.lock:
            store.conn.execute("BEGIN TRANSACTION")
            try:
                for t in sorted(drop):
                    store.conn.execute(
                        "MATCH (a:File {path: $p})-[e:IMPORTS]->(b:File {path: $t}) DELETE e",
                        {"p": path, "t": t},
                    )
                for t in sorted(add):
                    store.conn.execute(
                        "MATCH (a:File {path: $p}), (b:File {path: $t}) MERGE (a)-[:IMPORTS]->(b)",
                        {"p": path, "t": t},
                    )
                store.conn.execute("COMMIT")
            except BaseException:
                try:
                    store.conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        changed.add(path)
    return changed