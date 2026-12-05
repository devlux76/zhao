"""Transaction engine: begin, stage, status and abort over the per-repo tx store."""

from __future__ import annotations

import hashlib
import threading
import weakref
from typing import Any, Mapping, Sequence

from zhao import committer, fsio, journal, plugins, store, tx, tx_commit, txstore
from zhao.plugins import PackRegistry

__all__ = [
    "abort", "begin", "commit", "contention", "read_overlay", "record_reads", "stage", "status",
    "tx_lock", "txstore_for",
]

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
                txstore.sweep(ts)
                repo.store._txstore = ts
    return ts


def _envelope(exc: txstore.TxError, tx_id: str | None, ts: txstore.TxStore | None = None) -> dict[str, Any]:
    env = tx_commit.error_envelope(exc.code, str(exc), tx=tx_id)
    if exc.code == "tx_expired" and tx_id is not None and ts is not None:
        # Expired work stays visible: the combined diff is read from the pins, which outlive the tx.
        diffs = []
        for path, (_, before, staged) in sorted(txstore.files(ts, tx_id).items()):
            if staged is not None and staged != (before or b""):
                diffs.append(tx_commit.unified_diff(path, before or b"", staged))
        env["diff"] = "".join(diffs)
        env["tx_state"] = "expired"
    return env


def contention(repo: Any, tx_id: str | None, paths: Sequence[str]) -> list[dict[str, Any]]:
    """Advisory overlap with other open txs on ``paths``; never carries another tx's token."""
    ts = txstore_for(repo)
    wanted = set(paths)
    out: list[dict[str, Any]] = []
    for info in txstore.open_txs(ts):
        if info.tx == tx_id:
            continue
        overlap = sorted(wanted.intersection(txstore.files(ts, info.tx)))
        if overlap:
            out.append(
                {
                    "by": info.label,
                    "tx_hint": hashlib.sha256(info.tx.encode()).hexdigest()[:8],
                    "paths": overlap,
                }
            )
    return out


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
        return _envelope(exc, None, ts)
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
        return _envelope(exc, tx_id, ts)
    overlay = {path: staged for path, (_, _, staged) in files.items() if staged is not None}
    plans, deleted, err = tx.plan_batch(
        repo, edits, pack_registry=pack_registry, overlay=overlay
    )
    if err is not None:
        return {**err, "tx": tx_id, "staged": False}
    # Enforce the staged-byte cap before persisting anything: pin/stage commit one file
    # at a time, so a mid-loop refusal would leave earlier files staged with no op-log
    # row and a later commit would silently apply a batch the caller was told was
    # refused (Q4/M1).
    prospective = {
        path: (0 if staged is None else len(staged))
        for path, (_sha, _base, staged) in files.items()
    }
    for plan in plans:
        prospective[plan.path] = 0 if plan.post_image is None else len(plan.post_image)
    cap = txstore.max_bytes()
    total = sum(prospective.values())
    if total > cap:
        return _envelope(txstore.TxError("tx_too_large", f"{total} > {cap} bytes"), tx_id, ts)
    try:
        for plan in plans:
            # First touch pins the committed bytes; later touches hit the overlay.
            txstore.pin_file(ts, tx_id, plan.path, plan.pre_image)
            txstore.set_staged(ts, tx_id, plan.path, plan.post_image)
        op_index = txstore.add_op(
            ts, tx_id, tool, {"edits": [dict(e) for e in edits]}, [p.path for p in plans], deleted
        )
    except txstore.TxError as exc:
        return _envelope(exc, tx_id, ts)
    diff = "".join(
        tx_commit.unified_diff(p.path, p.pre_image or b"", p.post_image) for p in plans
    )
    return {
        "ok": True,
        "applied": False,
        "staged": True,
        "tx": tx_id,
        "contention": contention(repo, tx_id, [p.path for p in plans]),
        "op_index": op_index,
        "diff": diff,
        "validation": {
            p.path: tx_commit.validate_bytes(p.path, p.post_image, pack_registry=pack_registry, root=repo.root)
            for p in plans
        },
        "revisions": {p.path: journal.sha256_bytes(p.post_image) for p in plans},
    }


def _disk_bytes(repo: Any, rel: str) -> bytes | None:
    try:
        return fsio.contained_read(repo.root, rel)
    except OSError:  # gone, now a directory, unreadable: a write conflict, never a raw error
        return None


def status(repo: Any, tx_id: str, *, pack_registry: PackRegistry | None = None) -> dict[str, Any]:
    """Op log, combined diff base->staged, validation, and whether the pinned bases still hold."""
    ts = txstore_for(repo)
    try:
        info = txstore.get(ts, tx_id)
        files = txstore.files(ts, tx_id)
        op_log = txstore.ops(ts, tx_id)
    except txstore.TxError as exc:
        return _envelope(exc, tx_id, ts)
    diffs: list[str] = []
    validation: dict[str, Any] = {}
    conflicts: list[dict[str, Any]] = []
    for path, (base_sha, base_bytes, staged) in sorted(files.items()):
        if staged is not None:
            validation[path] = tx_commit.validate_bytes(path, staged, pack_registry=pack_registry, root=repo.root)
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
        "contention": contention(repo, tx_id, list(files)),
        "would_commit": not conflicts,
        "conflicts": conflicts,
    }


def read_overlay(repo: Any, tx_id: str) -> dict[str, bytes]:
    """Staged bytes of an open tx by path: the view its outline/inspect/diagnostics read."""
    ts = txstore_for(repo)
    txstore.get(ts, tx_id)
    return {
        path: staged
        for path, (_, _, staged) in sorted(txstore.files(ts, tx_id).items())
        if staged is not None
    }


def record_reads(
    repo: Any, tx_id: str, *, paths: Sequence[str] = (), names: Sequence[str] = (),
) -> None:
    """Record reads in a serializable tx's read set; snapshot txs do not track browsing (spec 6.3)."""
    ts = txstore_for(repo)
    info = txstore.get(ts, tx_id)
    if info.isolation == "serializable" and (paths or names):
        # Commit records carry leaf names (committer.names_for); a qualified read must match them.
        leaves = sorted({committer.leaf(n) for n in names if n})
        txstore.add_reads(ts, tx_id, paths, leaves)


def abort(repo: Any, tx_id: str) -> dict[str, Any]:
    """Discard a transaction's staged work; the repo files are never touched.

    Serialize with ``stage``/``commit`` so an abort cannot land between a commit's
    validation and its file writes (the bytes would be applied, then the state move
    to ``committed`` would refuse, leaving an "aborted" tx on disk).
    """
    with tx_lock(tx_id):
        ts = txstore_for(repo)
        try:
            txstore.set_state(ts, tx_id, "aborted")
        except txstore.TxError as exc:
            return _envelope(exc, tx_id, ts)
        return {"ok": True, "tx": tx_id, "tx_state": "aborted"}


def commit(
    repo: Any,
    tx_id: str,
    *,
    check: bool = False,
    rebase: bool = False,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Validate the tx's final state and land it as one journal batch (spec §6.4).

    ``rebase=True`` re-bases a refused tx onto the current committed state when every op
    replays cleanly; otherwise the tx stays open and nothing is committed.
    """
    with tx_lock(tx_id):
        return _commit_locked(
            repo, tx_id, check=check, rebase=rebase, pack_registry=pack_registry
        )


def _commit_locked(
    repo: Any,
    tx_id: str,
    *,
    check: bool,
    rebase: bool,
    pack_registry: PackRegistry | None,
) -> dict[str, Any]:
    from zhao.sdk import whole_word_ranges

    ts = txstore_for(repo)
    try:
        info = txstore.get(ts, tx_id)
        files = txstore.files(ts, tx_id)
        op_log = txstore.ops(ts, tx_id)
    except txstore.TxError as exc:
        state = exc.code[3:] if exc.code in ("tx_committed", "tx_aborted", "tx_expired") else None
        return {**_envelope(exc, tx_id, ts), "tx": tx_id, "tx_state": state}
    all_ops = [o["op_index"] for o in op_log]
    plans = [
        tx_commit.PlannedWrite(path, base_bytes, staged, expected_revision=base_sha)
        for path, (base_sha, base_bytes, staged) in sorted(files.items())
        if staged is not None and staged != base_bytes
    ]
    if not plans:
        txstore.set_state(ts, tx_id, "committed")
        return {
            "ok": True,
            "applied": True,
            "tx": tx_id,
            "tx_state": "committed",
            "batch_id": None,
            "paths": [],
        }

    # Cross-file delete-caller check over the final staged state (spec §6.4).
    delete_ops: dict[str, list[int]] = {}
    for op in op_log:
        if any(e.get("op") == "delete" for e in op["args"].get("edits", [])):
            for name in op["read_names"]:
                delete_ops.setdefault(name, []).append(op["op_index"])
    hits: list[dict[str, Any]] = []
    for name, indexes in delete_ops.items():
        for path, (_sha, _base, staged) in sorted(files.items()):
            if staged is not None and whole_word_ranges(staged, name):
                hits.append({"path": path, "name": name, "ops": indexes})
    if hits:
        first = hits[0]
        return _keep_open(
            ts,
            tx_id,
            {
                "ok": False,
                "applied": False,
                "tx": tx_id,
                "tx_state": "open",
                "error": {
                    "code": "has_callers",
                    "message": f"{len(hits)} deleted name(s) still referenced",
                    "path": first["path"],
                    "name": first["name"],
                    "ops": first["ops"],
                },
                "hits": hits,
            },
        )

    # Read set: every op's read names; serializable also keeps the browsed reads.
    read_names = {name for op in op_log for name in op["read_names"]}
    read_paths: set[str] = set()
    if info.isolation == "serializable":
        paths, names = txstore.reads(ts, tx_id)
        read_paths |= paths
        read_names |= names
    base_gen = info.base_gen if info.epoch == repo.store.epoch else None
    if base_gen is None and (read_names or read_paths):
        return _keep_open(
            ts, tx_id, _conflict_envelope(tx_id, [{"kind": "history_truncated", "ops": all_ops}])
        )

    res = tx_commit.commit_plan(
        repo,
        plans,
        apply=True,
        check=check,
        pack_registry=pack_registry,
        extra={"tx": tx_id, "tx_label": info.label},
        base_gen=base_gen,
        read_paths=sorted(read_paths),
        read_names=sorted(read_names),
        expected_epoch=info.epoch,
    )
    if res.get("applied") is True:
        # Bytes landed even when ok is False (reindex_failed, journal_commit_failed).
        txstore.set_state(ts, tx_id, "committed")
        return {**res, "tx": tx_id, "tx_state": "committed"}
    conflicts = _refusal_conflicts(repo, res, files, op_log)
    if conflicts:
        return _refused_with_rebase(
            repo, ts, tx_id, conflicts,
            check=check, rebase=rebase, pack_registry=pack_registry,
        )
    return _keep_open(ts, tx_id, {**res, "tx": tx_id, "tx_state": "open"})


def _refusal_conflicts(
    repo: Any, res: Mapping[str, Any], files: Any, op_log: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Map a commit_plan stale_revision refusal onto spec §6.4 conflict records."""
    err = res.get("error") or {}
    if err.get("code") != "stale_revision":
        return []
    reason = err.get("reason")
    if reason == "read_set_changed":
        names = set(err.get("names") or ())
        paths = set(err.get("paths") or ())
        ops = [
            o["op_index"]
            for o in op_log
            if (names & set(o["read_names"])) or (paths & set(o["paths"]))
        ]
        return [
            {
                "kind": "read",
                "names": sorted(names),
                "paths": sorted(paths),
                "by": {"batch_id": err.get("batch_id")},
                "ops": ops,
            }
        ]
    if reason == "history_truncated":
        return [{"kind": "history_truncated", "ops": [o["op_index"] for o in op_log]}]
    raw = err.get("path")
    if raw is None:
        return []
    out: list[dict[str, Any]] = []
    for path in [raw] if isinstance(raw, str) else list(raw):
        current = _disk_bytes(repo, path)
        out.append(
            {
                "kind": "write",
                "path": path,
                "base_revision": files[path][0] if path in files else None,
                "current_revision": None if current is None else journal.sha256_bytes(current),
                "ops": [o["op_index"] for o in op_log if path in o["paths"]],
            }
        )
    return out


def _conflict_envelope(tx_id: str, conflicts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "ok": False,
        "applied": False,
        "tx": tx_id,
        "tx_state": "open",
        "error": {"code": "tx_conflict", "message": f"{len(conflicts)} conflict(s)"},
        "conflicts": conflicts,
        "rebaseable": False,
    }


def _keep_open(ts: txstore.TxStore, tx_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """A refused commit leaves the tx open; touch it so it does not expire mid-retry."""
    try:
        txstore.touch(ts, tx_id)
    except txstore.TxError:
        pass
    return payload


_STRUCTURAL_OPS = frozenset({"replace_body", "insert_adjacent", "delete"})


def _symbol_source(
    rel: str, source: bytes | None, name_path: str, pack_registry: PackRegistry | None
) -> bytes | None:
    """Source bytes of one named symbol in ``source``; None when absent or unsupported."""
    if source is None:
        return None
    pack = plugins.pack_for_path(rel, pack_registry)
    if pack is None:
        return None
    for sym in store.extract_cached(pack, rel, source).symbols:
        if sym.name_path == name_path:
            return source[sym.start_byte:sym.end_byte]
    return None


def _symbol_changed(
    repo: Any,
    files: Mapping[str, tuple[str | None, bytes | None, bytes | None]],
    edit: Mapping[str, Any],
    pack_registry: PackRegistry | None,
) -> bool:
    """True when the symbol a structural edit touches differs from the tx's pinned base."""
    rel = edit.get("path")
    name_path = edit.get("name_path")
    if not isinstance(rel, str) or not isinstance(name_path, str):
        return True
    base = files[rel][1] if rel in files else None
    before = _symbol_source(rel, base, name_path, pack_registry)
    after = _symbol_source(rel, _disk_bytes(repo, rel), name_path, pack_registry)
    if before is None and after is None:
        return False  # created inside this tx by an earlier op: nothing committed to race with
    return before is None or after is None or before != after


def _replay(
    repo: Any, tx_id: str, *, pack_registry: PackRegistry | None = None
) -> tuple[bool, dict[str, Any], dict[str, bytes | None], dict[str, bytes | None]]:
    """Dry-run the tx's ops against the current committed state (spec §6.5).

    Returns ``(ok, preview, new_pins, new_staged)``. ``new_pins`` maps each touched path to
    its current committed bytes; ``new_staged`` maps it to the replayed post-image.
    """
    ts = txstore_for(repo)
    files = txstore.files(ts, tx_id)
    overlay: dict[str, bytes | None] = {}
    new_pins: dict[str, bytes | None] = {}
    replayed: list[int] = []
    failed: list[dict[str, Any]] = []
    for op in txstore.ops(ts, tx_id):
        index = op["op_index"]
        edits = op["args"].get("edits", [])
        live = {path: data for path, data in overlay.items() if data is not None}
        plans, _deleted, err = tx.plan_batch(
            repo, edits, overlay=live, pack_registry=pack_registry
        )
        if err is not None:
            failed.append({"op": index, "code": (err.get("error") or {}).get("code")})
            continue
        if any(
            edit.get("op") in _STRUCTURAL_OPS and _symbol_changed(repo, files, edit, pack_registry)
            for edit in edits
        ):
            failed.append({"op": index, "code": "symbol_changed"})
            continue
        for plan in plans:
            new_pins.setdefault(plan.path, plan.pre_image)
            overlay[plan.path] = plan.post_image
        replayed.append(index)
    preview = {"replayed": replayed, "failed": failed}
    return not failed, preview, new_pins, dict(overlay)


def _refused_with_rebase(
    repo: Any,
    ts: txstore.TxStore,
    tx_id: str,
    conflicts: list[dict[str, Any]],
    *,
    check: bool,
    rebase: bool,
    pack_registry: PackRegistry | None,
) -> dict[str, Any]:
    """Answer a tx_conflict refusal: report rebaseability, or rebase and commit when asked."""
    read_conflict = any(c.get("kind") == "read" for c in conflicts)
    ok, preview, new_pins, new_staged = _replay(repo, tx_id, pack_registry=pack_registry)
    rebaseable = ok and not read_conflict
    if rebase and rebaseable:
        txstore.rebase_reset(
            ts,
            tx_id,
            base_gen=repo.store._gen,
            epoch=repo.store.epoch,
            pins=new_pins,
            staged=new_staged,
        )
        return _commit_locked(repo, tx_id, check=check, rebase=False, pack_registry=pack_registry)
    envelope = _conflict_envelope(tx_id, conflicts)
    envelope["rebaseable"] = rebaseable
    envelope["rebase_preview"] = preview
    return _keep_open(ts, tx_id, envelope)

