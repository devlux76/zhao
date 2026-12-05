"""Optimistic-concurrency committer: a bounded history of applied commits per store."""

from __future__ import annotations

import collections
import os
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from zhao.store import GraphStore, rows


@dataclass(frozen=True)
class CommitRecord:
    """One applied commit: the generation it published and what it touched."""

    gen: int
    batch_id: str | None
    paths: frozenset[str]
    names: frozenset[str]


def history_size() -> int:
    """Ring size: ``ZHAO_COMMIT_HISTORY`` if a positive int, else 4096."""
    try:
        override = int(os.environ.get("ZHAO_COMMIT_HISTORY", ""))
    except ValueError:
        override = 0
    return override if override > 0 else 4096


class Committer:
    """Per-store commit history used to validate plans made at an older generation."""

    def __init__(self, lock: threading.RLock | None = None) -> None:
        # The store passes its writer lock so commit sections and write_tx serialize together.
        self.lock = lock if lock is not None else threading.RLock()
        self.history: collections.deque[CommitRecord] = collections.deque(
            maxlen=history_size()
        )

    @contextmanager
    def section(self) -> Iterator[None]:
        """Hold the committer lock for validate-then-apply."""
        with self.lock:
            yield

    def record(self, rec: CommitRecord) -> None:
        self.history.append(rec)

    def conflicts(
        self,
        base_gen: int | None,
        read_paths: Iterable[str],
        read_names: Iterable[str],
    ) -> dict[str, Any] | None:
        """Why a plan made at ``base_gen`` is stale, or None if its reads still hold."""
        if base_gen is None:
            return None
        # Copy first: previews check without the section while a commit may append.
        hist = tuple(self.history)
        if len(hist) == self.history.maxlen and hist[0].gen > base_gen + 1:
            return {"reason": "history_truncated"}
        rp = frozenset(read_paths)
        rn = frozenset(read_names)
        for rec in hist:
            if rec.gen <= base_gen:
                continue
            hit_paths = rec.paths & rp
            hit_names = rec.names & rn
            if hit_paths or hit_names:
                return {
                    "reason": "read_set_changed",
                    "batch_id": rec.batch_id,
                    "paths": sorted(hit_paths),
                    "names": sorted(hit_names),
                }
        return None


_REGISTRY_LOCK = threading.Lock()


def committer_for(store: GraphStore) -> Committer:
    """The one :class:`Committer` for ``store``, created lazily and kept on the store."""
    existing = getattr(store, "_committer", None)
    if existing is not None:
        return existing
    with _REGISTRY_LOCK:
        existing = getattr(store, "_committer", None)
        if existing is None:
            existing = Committer(store.writer_lock)
            store._committer = existing
        return existing


def leaf(name: str) -> str:
    """Last segment of a name path or dotted name (split on ``/`` then ``.``)."""
    return name.split("/")[-1].split(".")[-1]


def names_for(store: GraphStore, paths: Iterable[str]) -> frozenset[str]:
    """Leaf names of every symbol defined in, and ref target made from, ``paths``."""
    ps = sorted(set(paths))
    if not ps:
        return frozenset()
    out: set[str] = set()
    for (np,) in rows(
        store,
        "MATCH (s:Symbol) WHERE list_contains($ps, s.file) RETURN s.name_path",
        {"ps": ps},
    ):
        out.add(leaf(np))
    for (tn,) in rows(
        store,
        "MATCH (r:Ref) WHERE list_contains($ps, r.file) RETURN r.target_name",
        {"ps": ps},
    ):
        out.add(leaf(tn))
    return frozenset(out)


__all__ = [
    "CommitRecord",
    "Committer",
    "committer_for",
    "history_size",
    "leaf",
    "names_for",
]
