"""All-or-nothing single-file batch (m3.md §3.2), split out of zhao.write_ops
(500-line rule). ONE journal entry, ONE atomic write, ONE reindex; every op
re-resolves against the evolving intermediate source."""

from __future__ import annotations

from zhao.read import Repo, indexed_outline
from zhao.write import ApplyResult, SpliceResult, _apply_failure, _bytes_changed
from zhao.write import _candidates, _read_pre_image, _refusal, _sha, _unified_diff
from zhao.write_ops import (
    _commit,
    _delete_on,
    _insert_adjacent_on,
    _live_symbols,
    _plain_text_refusal,
    _replace_body_on,
    _text_edit_on,
)


# --- batch transaction (m3.md §3.2: all-or-nothing, ONE journal entry) -------

_STRUCTURAL = ("replace_body", "delete", "insert_adjacent")
# op -> (required keys, optional keys); path/revision/apply/check are batch-level.
_OP_KEYS = {
    "replace_body": ({"name_path", "code"}, {"indent"}),
    "insert_adjacent": ({"name_path", "position", "code"}, set()),
    "delete": ({"name_path"}, set()),
    "text_edit": ({"find", "replace"}, set()),
}


def _invalid_op(ops: list) -> str | None:
    """Schema check BEFORE anything runs: unknown op names or keys and missing
    required keys used to be dropped or defaulted silently (v1 usage audit)."""
    for i, op in enumerate(ops):
        if not isinstance(op, dict):
            return f"op[{i}] must be an object like {{'op': 'replace_body', ...}}"
        kind = op.get("op")
        if kind not in _OP_KEYS:
            return f"op[{i}]: unknown op {kind!r}; expected one of {', '.join(_OP_KEYS)}"
        required, optional = _OP_KEYS[kind]
        unknown = sorted(set(op) - required - optional - {"op"})
        missing = sorted(required - set(op))
        if unknown:
            allowed = ", ".join(sorted(required | optional))
            return f"op[{i}] ({kind}): unknown key(s) {', '.join(unknown)}; allowed: {allowed}"
        if missing:
            return f"op[{i}] ({kind}): missing required key(s) {', '.join(missing)}"
    return None


def _batch_conflict(
    path: str, source: bytes, symbols: list[dict], ops: list[dict]
) -> SpliceResult | None:
    """Two same-kind structural ops claiming the SAME symbol range.

    Orderable overlaps (different kinds, inserts) are left to sequential
    execution: they run in order or refuse with the op's own code.
    Unresolvable targets are skipped here and surface their own code later.
    """
    claims: set[tuple] = set()
    for op in ops:
        kind = op.get("op")
        if kind not in ("replace_body", "delete"):
            continue
        matches = [s for s in symbols if s["name_path"] == op.get("name_path")]
        if len(matches) != 1:
            continue
        sym = matches[0]
        claim = (kind, sym["start_byte"], sym["end_byte"])
        if claim in claims:
            return _refusal(source, "batch_conflict")
        claims.add(claim)
    return None


def _run_op(
    repo: Repo, path: str, source: bytes, symbols: list[dict], op: dict
) -> SpliceResult:
    """Dispatch one batch op against the current intermediate source.

    Op schema: {"op": <tool>, ...args} minus path/revision/apply — those are
    batch-level (the revision gate already ran on the pre-batch bytes).
    """
    kind = op.get("op")
    if kind == "replace_body":
        return _replace_body_on(
            path, source, symbols, op.get("name_path", ""), op.get("code", ""),
            None, op.get("indent", "    "), root=repo.root,
        )
    if kind == "insert_adjacent":
        return _insert_adjacent_on(
            path, source, symbols, op.get("name_path", ""), op.get("position", ""),
            op.get("code", ""), None, root=repo.root,
        )
    if kind == "delete":
        return _delete_on(repo, path, source, symbols, op.get("name_path", ""), None)
    if kind == "text_edit":
        return _text_edit_on(path, source, op.get("find", ""), op.get("replace", ""), None, root=repo.root)
    return _refusal(source, "unknown_target")  # unknown op name


def preview_batch(
    repo: Repo, path: str, ops: list[dict], revision: str | None = None
) -> SpliceResult:
    """Cumulative preview: each op re-resolved against the evolving source.

    ANY op refusal ⇒ the whole batch refuses with that op's error_code and
    the pre-batch bytes (zero mutation). Success carries the cumulative
    diff/byte count from the ORIGINAL bytes to the final intermediate.
    """
    if not ops:
        return _refusal(b"", "empty_batch")
    bad = _invalid_op(ops)
    if bad is not None:
        return _refusal(b"", "invalid_op", detail=bad)
    indexed_revision, symbols = indexed_outline(repo, path)
    if indexed_revision is None:
        # #170: non-code text files take text_edit-only batches, like text_edit.
        reason = (_plain_text_refusal(repo, path) if all(op["op"] == "text_edit" for op in ops)
                  else f"{path} is not indexed; on non-code files apply_batch takes only text_edit ops")
        if reason is not None:
            return _refusal(b"", "unindexed_file", detail=reason)
        indexed_revision = _sha(_read_pre_image(repo.root / path))  # disk is the only truth
    original = _read_pre_image(repo.root / path)
    source_revision = _sha(original) if original is not None else None
    if indexed_revision != source_revision or revision not in (None, source_revision):
        targets: list[dict] = []
        seen: set[tuple] = set()
        for op in ops:
            if op.get("op") not in _STRUCTURAL:
                continue
            for s in symbols:
                key = (s["name_path"], s["start_byte"])
                if s["name_path"] == op.get("name_path") and key not in seen:
                    seen.add(key)
                    targets.append(s)
        return _refusal(original or b"", "stale_revision", candidates=_candidates(path, targets))
    conflict = _batch_conflict(path, original, symbols, ops)
    if conflict is not None:
        return conflict

    source = original
    for i, op in enumerate(ops):
        result = _run_op(repo, path, source, symbols, op)
        if not result.ok:
            return SpliceResult(
                ok=False,
                new_source=original,  # zero mutation: the batch never landed
                validation=result.validation,
                error_code=result.error_code,
                candidates=result.candidates,
                diff=result.diff,
                bytes_changed=result.bytes_changed,
                callers=result.callers,
                occurrences=result.occurrences,
                detail=f"op[{i}] ({op['op']}) refused {result.error_code}"
                + (f": {result.detail}" if result.detail else ""),
            )
        source = result.new_source
        symbols = _live_symbols(path, source)  # re-resolve at shifted ranges
    return SpliceResult(
        ok=True,
        new_source=source,
        validation=result.validation,
        error_code=None,
        candidates=[],
        diff=_unified_diff(path, original, source),
        bytes_changed=_bytes_changed(original, source),
        source_revision=source_revision,  # disk bytes the preview actually used
    )


def apply_batch(
    repo: Repo, path: str, ops: list[dict], revision: str | None = None, *, check: bool = False
) -> ApplyResult:
    """All-or-nothing: ONE journal entry (pre-batch image), ONE atomic write,
    ONE reindex. Existing per-file undo_last restores the whole pre-batch."""
    preview = preview_batch(repo, path, ops, revision)
    if not preview.ok:
        return _apply_failure(preview)
    return _commit(repo, path, preview, check)
