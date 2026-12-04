"""Transaction engine: begin, stage, status and abort over the per-repo tx store."""

from __future__ import annotations

import threading
import weakref
from typing import Any, Mapping, Sequence

from zhao import fsio, journal, tx, tx_commit, txstore
from zhao.plugins import PackRegistry

__all__ = ["abort", "begin", "stage", "status", "tx_lock", "txstore_for"]

_TXSTORE_LOCK = threading.Lock()
_TX_LOCKS: "weakref.WeakValueDictionary[str, threading.RLock]" = weakref.WeakValueDictionary()
_TX_LOCKS_GUARD = threading.Lock()


def tx_lock(tx_id: str) -> threading.RLock:
    """Per-transaction lock: staging/committing one tx is serialized (plan + record must not interleave)."""
    with _TX_LOCKS_GUARD:
        lock = _TX_LOCKS.get(tx_id)
        if lock is None:
            lock = threading.RLock()
            _TX_LOCKS[tx_id] = lock
        return lock


def txstore_for(repo: Any) -> txstore.TxStore:
    """The repo's tx store, opened lazily and cached on ``repo.store._txstore``."""
    ts = repo.store._txstore
    if ts is None:
        with _TXSTORE_LOCK:
            ts = repo.store._txstore
            if ts is None:
                ts = txstore.open_txstore(repo.store_path)
                repo.store._txstore = ts
    return ts


def _envelope(exc: txstore.TxError, tx_id: str | None) -> dict[str, Any]:
    return tx_commit.error_envelope(exc.code, str(exc), tx=tx_id)


def begin(repo: Any, *, isolation: str = "snapshot", label: str | None = None) -> dict[str, Any]:
    """Start a transaction pinned to the repo's current generation and store epoch."""
    ts = txstore_for(repo)
    try:
        info = txstore.begin(
            ts,
            isolation=isolation,
            label=label,
            base_gen=repo.store._gen,
            epoch=repo.store.epoch,
        )
    except txstore.TxError as exc:
        return _envelope(exc, None)
    return {
        "ok": True,
        "tx": info.tx,
        "isolation": info.isolation,
        "label": info.label,
        "base_gen": info.base_gen,
        "expires_at": info.created + txstore.idle_ttl(),
        "contention": [],
    }


def stage(
    repo: Any,
    tx_id: str,
    tool: str,
    edits: Sequence[Mapping[str, Any]],
    *,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Plan a batch against the tx's staged view and record it; nothing touches disk."""
    with tx_lock(tx_id):
        return _stage_locked(repo, tx_id, tool, edits, pack_registry=pack_registry)


def _stage_locked(
    repo: Any,
    tx_id: str,
    tool: str,
    edits: Sequence[Mapping[str, Any]],
    *,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    ts = txstore_for(repo)
    try:
        txstore.get(ts, tx_id)
        files = txstore.files(ts, tx_id)
    except txstore.TxError as exc:
        return _envelope(exc, tx_id)
    overlay = {path: staged for path, (_, _, staged) in files.items() if staged is not None}
    plans, deleted, err = tx.plan_batch(
        repo, edits, pack_registry=pack_registry, overlay=overlay
    )
    if err is not None:
        return {**err, "tx": tx_id, "staged": False}
    try:
        for plan in plans:
            # First touch pins the committed bytes; later touches hit the overlay.
            txstore.pin_file(ts, tx_id, plan.path, plan.pre_image)
            txstore.set_staged(ts, tx_id, plan.path, plan.post_image)
        op_index = txstore.add_op(
            ts, tx_id, tool, {"edits": [dict(e) for e in edits]}, [p.path for p in plans], deleted
        )
    except txstore.TxError as exc:
        return _envelope(exc, tx_id)
    diff = "".join(
        tx_commit.unified_diff(p.path, p.pre_image or b"", p.post_image) for p in plans
    )
    return {
        "ok": True,
        "applied": False,
        "staged": True,
        "tx": tx_id,
        "op_index": op_index,
        "diff": diff,
        "validation": {
            p.path: tx_commit.validate_bytes(p.path, p.post_image, pack_registry=pack_registry)
            for p in plans
        },
        "revisions": {p.path: journal.sha256_bytes(p.post_image) for p in plans},
    }


def _disk_bytes(repo: Any, rel: str) -> bytes | None:
    try:
        return fsio.contained_read(repo.root, rel)
    except (FileNotFoundError, NotADirectoryError):
        return None


def status(repo: Any, tx_id: str, *, pack_registry: PackRegistry | None = None) -> dict[str, Any]:
    """Op log, combined diff base->staged, validation, and whether the pinned bases still hold."""
    ts = txstore_for(repo)
    try:
        info = txstore.get(ts, tx_id)
        files = txstore.files(ts, tx_id)
        op_log = txstore.ops(ts, tx_id)
    except txstore.TxError as exc:
        return _envelope(exc, tx_id)
    diffs: list[str] = []
    validation: dict[str, Any] = {}
    conflicts: list[dict[str, Any]] = []
    for path, (base_sha, base_bytes, staged) in sorted(files.items()):
        if staged is not None:
            validation[path] = tx_commit.validate_bytes(path, staged, pack_registry=pack_registry)
        before = base_bytes or b""
        after = staged or b""
        if before != after:
            diffs.append(tx_commit.unified_diff(path, before, after))
        current = _disk_bytes(repo, path)
        current_sha = None if current is None else journal.sha256_bytes(current)
        if current_sha != base_sha:
            conflicts.append(
                {
                    "kind": "write",
                    "path": path,
                    "base_revision": base_sha,
                    "current_revision": current_sha,
                    "ops": [o["op_index"] for o in op_log if path in o["paths"]],
                }
            )
    return {
        "ok": True,
        "tx": tx_id,
        "tx_state": info.state,
        "ops": [
            {"op_index": o["op_index"], "tool": o["tool"], "paths": o["paths"]} for o in op_log
        ],
        "diff": "".join(diffs),
        "validation": validation,
        "would_commit": not conflicts,
        "conflicts": conflicts,
    }


def abort(repo: Any, tx_id: str) -> dict[str, Any]:
    """Discard a transaction's staged work; the repo files are never touched."""
    ts = txstore_for(repo)
    try:
        txstore.set_state(ts, tx_id, "aborted")
    except txstore.TxError as exc:
        return _envelope(exc, tx_id)
    return {"ok": True, "tx": tx_id, "tx_state": "aborted"}

