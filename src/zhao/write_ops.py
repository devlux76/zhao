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

import re
import subprocess
import textwrap
import uuid
from pathlib import Path

from zhao import container_check
from zhao.indexer import index_repo
from zhao.journal import Journal, atomic_write, mark_committed, open_repo_journal, record
from zhao.packs import pack_for_path, parse_source
from zhao.read import Repo, indexed_outline, uses_of_definition
from zhao.dynamic_callers import possible_method_callers
from zhao.edit_guard import is_python, tidy_blank_lines
from zhao.write import (
    ApplyResult,
    SpliceResult,
    _apply_failure,
    _body_refusal,
    _bytes_changed,
    _indexed_file,
    _preview_stale,
    _read_pre_image,
    _refusal,
    _sha,
    _store_file,
    _structural_gate,
    _unified_diff,
    replace_splice,
    syntax_detail,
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
    if pack is None:
        return []  # plain text file (text_edit-only batches): no symbols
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


def _finish(path: str, source: bytes, new_source: bytes, root: Path) -> SpliceResult:
    """Validate the whole file + diff/byte accounting (replace_body's tail)."""
    validation = validate(new_source, path, source, root=root)
    return SpliceResult(
        ok=validation.ok,
        new_source=new_source,
        validation=validation,
        error_code=None if validation.ok else validation.error_code or "syntax_rejected",
        candidates=[],
        diff=_unified_diff(path, source, new_source),
        bytes_changed=_bytes_changed(source, new_source),
        source_revision=_sha(source),
        detail=None if validation.ok else syntax_detail(path, new_source, validation),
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
        mark_committed(j, batch_id)
        index_repo(repo.root, repo.graph)
    finally:
        j.conn.close()  # close-after-apply hygiene (m3.md §3.5, c6d7f84)
    return ApplyResult(
        applied=True,
        new_revision=_sha(preview.new_source),  # == file_revision; also for plain text files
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
    *, root: Path
) -> SpliceResult:
    """Batch-side replace_body: identical gates/splice to the frozen M2 op."""
    sym, refusal = _structural_gate(path, source, symbols, name_path, revision)
    if refusal is not None:
        return refusal
    refusal = _body_refusal(path, source, sym)
    if refusal is not None:
        return refusal
    new_source, refusal = replace_splice(path, source, sym, code, indent)
    if refusal is not None:
        return refusal
    return _finish(path, source, new_source, root)


def _insert_adjacent_on(
    path: str,
    source: bytes | None,
    symbols: list[dict],
    name_path: str,
    position: str,
    code: str,
    revision: str | None,
    indexed_revision: str | None = None,
    *, root: Path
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
        return _refusal(source, "invalid_position",
                        detail=f"position must be 'before' or 'after', got {position!r}")

    pack = pack_for_path(path)
    code_bytes = code.encode("utf-8")
    new_syms, _refs, _imports = pack.extract(parse_source(pack, path, code_bytes), code_bytes)
    if not new_syms:  # a body-only snippet: insert_adjacent inserts whole definitions
        return _refusal(source, "no_definition", detail=(
            "code must be one or more complete definitions (def/class with header); "
            "to change an existing body use replace_body"))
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
            return _refusal(source, "collision", detail=f"{full} already exists in {path}")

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

    # PEP 8: two blank lines around top-level Python definitions, one elsewhere.
    gap = eol * (2 if is_python(path) and not prefix else 1)
    if position == "before":
        point = line_start
        insert = body + gap  # blank line(s) between the new def and the target
    else:
        nl = source.find(b"\n", sym["end_byte"])
        point = nl + 1 if nl != -1 else len(source)
        insert = gap + body  # blank line(s) between the target and the new def
    return _finish(path, source, source[:point] + insert + source[point:], root)


def _live_callers(
    repo: Repo, callers: list[dict], path: str, source: bytes, symbols: list[dict], name_path: str
) -> list[dict]:
    """Drop same-file callers an earlier op of THIS batch already rewrote.

    The graph is the pre-batch index; inside apply_batch the source has moved
    on. A same-file caller still counts only while its enclosing symbol exists
    in the evolving source AND still mentions the name (module-level callers
    are always kept). Outside a batch source == index, so nothing is dropped.
    """
    try:
        if (repo.root / path).read_bytes() == source:
            return callers  # not inside a batch: the graph IS this source
    except OSError:
        pass
    segs = [s for s in name_path.split("/") if not s.isdigit()]  # Elixir Mod/fun/2
    word = re.compile(rb"\b" + re.escape((segs or [name_path])[-1].encode()) + rb"\b")
    out = []
    for c in callers:
        if c.get("file") == path and c.get("in_symbol"):
            live = [s for s in symbols if s["name_path"] == c["in_symbol"]]
            if not any(word.search(source, s["start_byte"], s["end_byte"]) for s in live):
                continue
        out.append(c)
    return out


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
    found = uses_of_definition(repo, name_path, path) + possible_method_callers(repo, path, name_path)
    callers = _live_callers(repo, found, path, source, symbols, name_path)
    if callers:
        possible = sum(1 for c in callers if c.get("possible"))
        return _refusal(source, "has_callers", callers=callers, detail=(
            f"{len(callers) - possible} resolved caller(s) and {possible} possible "
            f"obj.{name_path.rsplit('/', 1)[-1]}() call(s) (possible: true) still reference "
            f"{name_path}; update or remove them first (error.callers). If every "
            "possible call targets another class, delete with text_edit instead"))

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
    new_source = source[:start] + source[stop:]
    if is_python(path):  # PEP 8: never leave 3+ blank lines or a blank tail
        top_level = source[line_start : sym["start_byte"]] == b""
        new_source = tidy_blank_lines(new_source, start, eol, top_level=top_level)
    return _finish(path, source, new_source, repo.root)


def _text_edit_on(
    path: str,
    source: bytes,
    find: str,
    replace: str,
    revision: str | None,
    *, root: Path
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
        return _refusal(source, "unknown_target", detail=(
            "find text does not occur in the file (it must match exactly, "
            "including whitespace and line endings)" if fb else "find must be non-empty"))
    if len(offsets) > 1:
        return _refusal(source, "ambiguous_match", occurrences=offsets[:20], detail=(
            f"find occurs {len(offsets)} times; include more surrounding text "
            "so it occurs exactly once"))
    if revision is not None and revision != _sha(source):
        return _refusal(source, "stale_revision")
    off = offsets[0]
    if _ending(source) == "\r\n":  # CRLF file: a bare-LF replacement would mix endings
        rb = rb.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return _finish(path, source, source[:off] + rb + source[off + len(fb) :], root)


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
        path, source, symbols, name_path, position, code, revision, indexed_revision, root=repo.root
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


def _plain_text_refusal(repo: Repo, path: str) -> str | None:
    """Why an UNINDEXED file cannot take a text_edit, or None when it can (#170).

    Non-code text files (README.md, pyproject.toml, *.json, ...) are editable
    with text_edit: journaled and undoable like any write, never syntax
    checked. Files a language pack owns must be indexed (git-ignored .py ...).
    """
    if pack_for_path(path) is not None:
        return (f"{path} has a supported extension but is not indexed: it is git-ignored "
                "or was excluded; Zhao never edits ignored source files")
    if path.split("/", 1)[0] == ".git":
        return "files under .git/ are never edited"
    target = repo.root / path
    if not target.is_file():
        return f"{path} does not exist (text_edit edits existing files only)"
    if target.stat().st_size > 2_000_000:
        return f"{path} is larger than 2 MB"
    try:
        target.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return f"{path} is not UTF-8 text"
    ignored = subprocess.run(["git", "-C", str(repo.root), "check-ignore", "-q", "--", path],
                             capture_output=True).returncode == 0
    if ignored:
        return f"{path} is git-ignored"
    return None


def preview_text_edit(
    repo: Repo, path: str, find: str, replace: str, revision: str | None = None
) -> SpliceResult:
    """Preview an exact literal byte replacement; never mutates anything."""
    plain = not _indexed_file(repo, path)
    if plain:
        reason = _plain_text_refusal(repo, path)
        if reason is not None:
            return _refusal(b"", "unindexed_file", detail=reason)
    source = _read_pre_image(repo.root / path)
    if source is None or (not plain and revision is None and indexed_outline(repo, path)[0] != _sha(source)):
        return _refusal(source or b"", "stale_revision")  # deleted after indexing
    return _text_edit_on(path, source, find, replace, revision, root=repo.root)


def apply_text_edit(
    repo: Repo, path: str, find: str, replace: str, revision: str | None = None, *, check: bool = False
) -> ApplyResult:
    preview = preview_text_edit(repo, path, find, replace, revision)
    if not preview.ok:
        return _apply_failure(preview)
    return _commit(repo, path, preview, check)


# Batch transaction lives in zhao.write_batch (500-line rule); re-exported.
from zhao.write_batch import _STRUCTURAL, apply_batch, preview_batch  # noqa: E402,F401
