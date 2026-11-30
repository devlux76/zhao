"""M3.2 single-file write ops (m3.md §3.2): insert_adjacent, delete,
text_edit and the all-or-nothing batch transaction.

Every op follows the M2.1 convention: resolve → revision gate (I3) → splice
→ whole-file validate (I5) → preview; preview never mutates. Apply journals
the pre-image FIRST, then one atomic write and one reindex through the same
incremental engine (resolution preservation, m3.md §4). Refusals are
structured and carry the preview's fields unchanged (preview-is-a-promise).

The ``*_on`` cores run against an explicit (source, symbols) pair so a batch
can re-resolve every op against the EVOLVING intermediate source (the graph
is only reindexed once, after the whole batch lands). Single-op previews
feed the cores the on-disk bytes + the stored outline.

New error codes: collision, has_callers (callers attached), ambiguous_match
(occurrence offsets attached), batch_conflict, empty_batch. This module is re-exported
through zhao.write (the public import surface).

m3.md §3.6: every preview binds the source bytes it read (source_revision),
and the shared ``_commit`` re-checks disk immediately before journaling. A
concurrent external edit therefore refuses with stale_revision and zero
mutation. The check-to-write window against EXTERNAL editors is residual
(Zhao writers serialize via the store lock); file mode bits are preserved
by atomic_write while ownership/ACLs/xattrs are not (documented there).
"""

from __future__ import annotations

import textwrap
import uuid

from zhao import container_check
from zhao.indexer import index_repo
from zhao.journal import Journal, atomic_write, open_repo_journal, record
from zhao.packs import pack_for_path, parse_source
from zhao.read import Repo, indexed_outline, uses_of_definition
from zhao.write import (
    ApplyResult,
    SpliceResult,
    _apply_failure,
    _body_refusal,
    _bytes_changed,
    _candidates,
    _indexed_file,
    _preview_stale,
    _read_pre_image,
    _refusal,
    _sha,
    _splice,
    _store_file,
    _structural_gate,
    _unified_diff,
    file_revision,
    validate,
)


def _ending(source: bytes) -> str:
    """Dominant line ending (same rule as write._splice)."""
    crlf = source.count(b"\r\n")
    lf_only = source.count(b"\n") - crlf
    return "\r\n" if crlf > lf_only else "\n"


def _live_symbols(path: str, source: bytes) -> list[dict]:
    """Fresh pack extraction of ``source`` in outline-dict shape (no graph).

    Batch steps re-resolve against these: ranges track the evolving bytes,
    not the stale stored outline (I1 inside a batch).
    """
    pack = pack_for_path(path)
    tree = parse_source(pack, path, source)
    syms, _refs, _imports = pack.extract(tree, source)
    return [
        {
            "name_path": s.name_path,
            "kind": s.kind,
            "start_byte": s.start_byte,
            "end_byte": s.end_byte,
            "body_start": s.body_start,
            "body_end": s.body_end,
            "body_status": s.body_status,
        }
        for s in syms
    ]


def _finish(path: str, source: bytes, new_source: bytes) -> SpliceResult:
    """Validate the whole file + diff/byte accounting (replace_body's tail)."""
    validation = validate(new_source, path)
    return SpliceResult(
        ok=validation.ok,
        new_source=new_source,
        validation=validation,
        error_code=None if validation.ok else "syntax_rejected",
        candidates=[],
        diff=_unified_diff(path, source, new_source),
        bytes_changed=_bytes_changed(source, new_source),
        source_revision=_sha(source),
    )


def _commit(repo: Repo, path: str, preview: SpliceResult, check: bool) -> ApplyResult:
    """Check the proposal, re-verify disk, then journal, write, and reindex."""
    contents = {path: preview.new_source}
    checked = container_check.check_repo(repo.root, contents, contents) if check else None
    if checked is not None and not checked.ok:
        return _apply_failure(preview, "check_failed", checked)
    target = repo.root / path
    pre_image = _read_pre_image(target)
    if pre_image is None or _preview_stale(preview, pre_image):
        return _apply_failure(preview, "stale_revision", checked)
    if preview.new_source == pre_image:  # byte-identical: nothing to journal
        return ApplyResult(applied=True, new_revision=_sha(pre_image),
                           validation=preview.validation, check=checked)
    batch_id = uuid.uuid4().hex
    j: Journal = open_repo_journal(_store_file(repo))
    try:
        record(j, batch_id, path, pre_image, _sha(pre_image), _sha(preview.new_source),
               check_digests=checked.digests if checked else None)
        atomic_write(target, preview.new_source)
        index_repo(repo.root, repo.graph)
    finally:
        j.conn.close()  # close-after-apply hygiene (m3.md §3.5, c6d7f84)
    return ApplyResult(
        applied=True,
        new_revision=file_revision(repo, path),
        batch_id=batch_id,
        validation=preview.validation,
        diff=preview.diff,
        bytes_changed=preview.bytes_changed,
        check=checked,
    )


# --- op cores (explicit source + symbols; batch re-resolves per step) -------


def _replace_body_on(
    path: str,
    source: bytes,
    symbols: list[dict],
    name_path: str,
    code: str,
    revision: str | None,
    indent: str,
) -> SpliceResult:
    """Batch-side replace_body: identical gates/splice to the frozen M2 op."""
    sym, refusal = _structural_gate(path, source, symbols, name_path, revision)
    if refusal is not None:
        return refusal
    refusal = _body_refusal(path, source, sym)
    if refusal is not None:
        return refusal
    new_source = _splice(source, sym["body_start"], sym["body_end"], code, indent)
    return _finish(path, source, new_source)


def _insert_adjacent_on(
    path: str,
    source: bytes | None,
    symbols: list[dict],
    name_path: str,
    position: str,
    code: str,
    revision: str | None,
    indexed_revision: str | None = None,
) -> SpliceResult:
    """Insert a FULL definition before/after the target at the same scope.

    Collision rule (m3.md §3.2): the snippet's symbols are prefixed with the
    target's scope and must not match an EXISTING name_path — a module-level
    `double` does not collide with `Calc/double`. Neighbors are never
    rewritten; the insertion only adds bytes (spacing polish is M3.5).
    """
    sym, refusal = _structural_gate(path, source, symbols, name_path, revision, indexed_revision)
    if refusal is not None:
        return refusal
    if position not in ("before", "after"):
        return _refusal(source, "unknown_target")

    pack = pack_for_path(path)
    code_bytes = code.encode("utf-8")
    new_syms, _refs, _imports = pack.extract(parse_source(pack, path, code_bytes), code_bytes)
    if not new_syms:
        return _refusal(source, "unknown_target")  # no definition found in code
    # Target scope for the collision gate. Generic name_paths nest one
    # ``/``-segment deep (Calc/double); Elixir appends the ARITY, so its
    # pack answers the scope directly (bug 0386dbb): a sibling of
    # Mod/fun/arity shares the MODULE scope, not ``Mod/fun``.
    scope_of = getattr(pack, "sibling_scope", None)
    if scope_of is not None:
        scope = scope_of(name_path)
    else:
        scope = name_path.rsplit("/", 1)[0] if "/" in name_path else ""
    existing = {s["name_path"] for s in symbols}
    for ns in new_syms:
        full = f"{scope}/{ns.name_path}" if scope else ns.name_path
        if full in existing:
            return _refusal(source, "collision")

    eol = _ending(source).encode("utf-8")
    normalized = textwrap.dedent(code.replace("\r\n", "\n").replace("\r", "\n"))
    if not normalized.endswith("\n"):
        normalized += "\n"
    line_start = source.rfind(b"\n", 0, sym["start_byte"]) + 1
    indent_ws = source[line_start : sym["start_byte"]]
    if indent_ws.strip():
        indent_ws = b""
    prefix = indent_ws.decode("utf-8")
    lines = normalized.split("\n")[:-1]
    # Continuation lines take the target's own-line indentation — EXCEPT
    # empty lines, which keep ZERO trailing whitespace (bug 2b74ace, same
    # rule as _splice's bug 0104751 fix; eval/dogfood/oracle.py
    # insert_adjacent is synced to this exact rule).
    body = (
        "\n".join(prefix + ln if ln else "" for ln in lines) + "\n"
    ).encode("utf-8")
    if eol == b"\r\n":
        body = body.replace(b"\n", b"\r\n")

    if position == "before":
        point = line_start
        insert = body + eol  # blank line between the new def and the target
    else:
        nl = source.find(b"\n", sym["end_byte"])
        point = nl + 1 if nl != -1 else len(source)
        insert = eol + body  # blank line between the target and the new def
    return _finish(path, source, source[:point] + insert + source[point:])


def _delete_on(
    repo: Repo,
    path: str,
    source: bytes | None,
    symbols: list[dict],
    name_path: str,
    revision: str | None,
    indexed_revision: str | None = None,
) -> SpliceResult:
    """Remove a whole definition; resolved callers ⇒ has_callers + list."""
    sym, refusal = _structural_gate(path, source, symbols, name_path, revision, indexed_revision, delete=True)
    if refusal is not None:
        return refusal
    callers = uses_of_definition(repo, name_path, path)
    if callers:
        return _refusal(source, "has_callers", callers=callers)

    start, end = sym["start_byte"], sym["end_byte"]
    eol = _ending(source).encode("utf-8")
    nl = source.find(b"\n", end)
    stop = nl + 1 if nl != -1 else len(source)  # consume the def's own newline
    line_start = source.rfind(b"\n", 0, start) + 1
    n = len(eol)
    # Whole lines only (bug c61c8fc): splice from the def's LINE start, never
    # from the token column — an indented def otherwise leaves its first
    # indent characters behind (a space-only line mid-file, or a leading
    # space glued onto whatever follows the def's last line).
    start = line_start
    # Consume one preceding blank line so the neighbor gap stays verbatim.
    if (
        line_start >= 2 * n
        and source[line_start - n : line_start] == eol
        and source[line_start - 2 * n : line_start - n] == eol
    ):
        start = line_start - n
    return _finish(path, source, source[:start] + source[stop:])


def _text_edit_on(
    path: str,
    source: bytes,
    find: str,
    replace: str,
    revision: str | None,
) -> SpliceResult:
    """Exact literal byte replacement (the edit-engine escape hatch).

    No structural addressing: find must occur EXACTLY ONCE (0 ⇒
    unknown_target, >1 ⇒ ambiguous_match + ascending offsets). The revision
    refusal may carry empty candidates — there is no structural target.
    """
    fb, rb = find.encode("utf-8"), replace.encode("utf-8")
    offsets: list[int] = []
    i = source.find(fb)
    while i != -1:
        offsets.append(i)
        i = source.find(fb, i + 1)
    if not offsets:
        return _refusal(source, "unknown_target")
    if len(offsets) > 1:
        return _refusal(source, "ambiguous_match", occurrences=offsets)
    if revision is not None and revision != _sha(source):
        return _refusal(source, "stale_revision")
    off = offsets[0]
    return _finish(path, source, source[:off] + rb + source[off + len(fb) :])


# --- public preview/apply pairs (import surface: zhao.write) --------------


def preview_insert_adjacent(
    repo: Repo,
    path: str,
    name_path: str,
    position: str,
    code: str,
    revision: str | None = None,
) -> SpliceResult:
    """Preview an adjacent full-definition insert; never mutates anything."""
    indexed_revision, symbols = indexed_outline(repo, path)
    if indexed_revision is None:
        return _refusal(b"", "unindexed_file")
    source = _read_pre_image(repo.root / path)
    return _insert_adjacent_on(
        path, source, symbols, name_path, position, code, revision, indexed_revision
    )


def apply_insert_adjacent(
    repo: Repo,
    path: str,
    name_path: str,
    position: str,
    code: str,
    revision: str | None = None, *, check: bool = False,
) -> ApplyResult:
    preview = preview_insert_adjacent(repo, path, name_path, position, code, revision)
    if not preview.ok:
        return _apply_failure(preview)
    return _commit(repo, path, preview, check)


def preview_delete(
    repo: Repo, path: str, name_path: str, revision: str | None = None
) -> SpliceResult:
    """Preview removing a definition; never mutates anything."""
    indexed_revision, symbols = indexed_outline(repo, path)
    if indexed_revision is None:
        return _refusal(b"", "unindexed_file")
    source = _read_pre_image(repo.root / path)
    return _delete_on(repo, path, source, symbols, name_path, revision, indexed_revision)


def apply_delete(
    repo: Repo, path: str, name_path: str, revision: str | None = None, *, check: bool = False
) -> ApplyResult:
    preview = preview_delete(repo, path, name_path, revision)
    if not preview.ok:
        return _apply_failure(preview)
    return _commit(repo, path, preview, check)


def preview_text_edit(
    repo: Repo, path: str, find: str, replace: str, revision: str | None = None
) -> SpliceResult:
    """Preview an exact literal byte replacement; never mutates anything."""
    if not _indexed_file(repo, path):
        return _refusal(b"", "unindexed_file")
    source = _read_pre_image(repo.root / path)
    if source is None or (revision is None and indexed_outline(repo, path)[0] != _sha(source)):
        return _refusal(source or b"", "stale_revision")  # deleted after indexing
    return _text_edit_on(path, source, find, replace, revision)


def apply_text_edit(
    repo: Repo, path: str, find: str, replace: str, revision: str | None = None, *, check: bool = False
) -> ApplyResult:
    preview = preview_text_edit(repo, path, find, replace, revision)
    if not preview.ok:
        return _apply_failure(preview)
    return _commit(repo, path, preview, check)


# --- batch transaction (m3.md §3.2: all-or-nothing, ONE journal entry) -------

_STRUCTURAL = ("replace_body", "delete", "insert_adjacent")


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
            None, op.get("indent", "    "),
        )
    if kind == "insert_adjacent":
        return _insert_adjacent_on(
            path, source, symbols, op.get("name_path", ""), op.get("position", ""),
            op.get("code", ""), None,
        )
    if kind == "delete":
        return _delete_on(repo, path, source, symbols, op.get("name_path", ""), None)
    if kind == "text_edit":
        return _text_edit_on(path, source, op.get("find", ""), op.get("replace", ""), None)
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
    indexed_revision, symbols = indexed_outline(repo, path)
    if indexed_revision is None:
        return _refusal(b"", "unindexed_file")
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
    for op in ops:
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
