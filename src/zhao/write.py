"""Production write API (m2.md §3.1): resolve → splice → validate → preview.

The splice and validation algorithms are ports of the frozen M0 spike
(``zhao.spike.edit`` / ``zhao.spike.validate``); the spike is never
imported here and stays unchanged as the B0 artifact. Preview never mutates
anything. Apply journals the pre-image first, then writes via tmp+rename and
reindexes through the incremental (per-file) indexer.

Error codes: unknown_target, ambiguous_target, stale_revision,
syntax_rejected, unindexed_file. All refusals are structured and actionable.

M3.2 (m3.md §3.2) adds insert_adjacent / delete / text_edit / batch in
``zhao.write_ops``, re-exported here so every op is importable from
``zhao.write``. SpliceResult/ApplyResult carry optional ``callers`` and
``occurrences`` lists (defaulted; frozen M2 constructions stay valid).

M3.6 (m3.md §3.6) binds every successful preview to the exact source bytes it
used via ``SpliceResult.source_revision``. Each apply re-reads the file and
refuses with ``stale_revision`` (zero mutation) if those bytes changed in the
preview→commit window. Residual limitation: a check-to-write window against
EXTERNAL editors remains — no lock can eliminate it; Zhao writers serialize
via the store lock (0c93f84). File mode bits are preserved by ``atomic_write``;
ownership/ACLs/xattrs are not (tmp+replace semantics), hard links are
intentionally broken by the inode swap, and symlinks are replaced as regular
files (see ``zhao.journal.atomic_write``).
"""

from __future__ import annotations

import difflib
import hashlib
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from zhao import container_check
from zhao.graph import _rows
from zhao.indexer import index_repo
from zhao.journal import Journal, atomic_write, open_repo_journal, record
from zhao.journal import _read_image as _read_pre_image
from zhao.packs import BODY_AMBIGUOUS, BODY_EMPTY, BODY_OK, pack_for_path, parse_source
from zhao.read import Repo, indexed_outline


@dataclass(frozen=True)
class Range:
    """Byte range of a validation error (spike Validation shape)."""

    start_byte: int
    end_byte: int


@dataclass(frozen=True)
class Validation:
    ok: bool
    errors: list[Range]


@dataclass(frozen=True)
class SpliceResult:
    ok: bool
    new_source: bytes
    validation: Validation
    error_code: str | None
    candidates: list[dict]
    diff: str
    bytes_changed: int
    # M3.2 optional attachments (m3.md §3.2 resolved shapes): callers mirror
    # read.uses hits (file + in_symbol minimum); occurrences are ascending
    # byte offsets. Defaulted so frozen M2 assertions stay valid.
    callers: list[dict] = field(default_factory=list)
    occurrences: list[int] = field(default_factory=list)
    # m3.md §3.6 race binding: sha256 of the EXACT bytes this preview read.
    # Defaulted so frozen constructions stay valid; every successful preview
    # produced here sets it, and every apply compares it to current disk bytes.
    source_revision: str | None = None


@dataclass(frozen=True)
class ApplyResult:
    applied: bool
    new_revision: str | None = None
    batch_id: str | None = None
    validation: Validation = field(default_factory=lambda: Validation(True, []))
    diff: str = ""
    bytes_changed: int = 0
    error_code: str | None = None
    candidates: list[dict] = field(default_factory=list)
    callers: list[dict] = field(default_factory=list)
    occurrences: list[int] = field(default_factory=list)
    check: container_check.CheckResult | None = None


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_revision(repo: Repo, path: str) -> str:
    """Current revision = sha256 of the file's on-disk bytes."""
    return _sha((repo.root / path).read_bytes())


def _indexed_file(repo: Repo, path: str) -> bool:
    """True only for a stored File node with a supported language pack."""
    if pack_for_path(path) is None:
        return False
    return bool(
        _rows(repo.graph, "MATCH (f:File {path: $p}) RETURN f.path", {"p": path})
    )


def _candidates(path: str, symbols: list[dict]) -> list[dict]:
    """tool-surface §1 candidate shape: path, name_path, stored range."""
    return [
        {
            "path": path,
            "name_path": s["name_path"],
            "range": [s["start_byte"], s["end_byte"]],
        }
        for s in symbols
    ]


_BODY_REFUSALS = {BODY_EMPTY: "empty_body", BODY_AMBIGUOUS: "ambiguous_target"}


def _body_refusal(path: str, source: bytes, sym: dict) -> SpliceResult | None:
    """replace_body's body gate, on ``body_status`` only (bug 914582b review).
    An empty do-block has nothing to splice into and a multi-clause function
    has no single body; both refuse rather than splice over the def or a
    sibling. A NULL status (Elixir row from before the column) is unknown and
    refuses as stale until the file is re-extracted."""
    status = sym.get("body_status")
    if status == BODY_OK:
        return None
    code = _BODY_REFUSALS.get(status, "stale_revision")
    return _refusal(source, code, candidates=_candidates(path, [sym]))


def _dedent_keeping_blank(normalized: str) -> list[str]:
    """``textwrap.dedent`` over the non-blank lines. A whitespace-only line
    keeps its characters past the common margin (dedent blanked it, so an
    unchanged body lost bytes); a truly empty line stays empty."""
    lines = normalized.split("\n")
    margin = os.path.commonprefix(
        [line[: len(line) - len(line.lstrip(" \t"))] for line in lines if line.strip()]
    )
    return [line[len(margin):] if line.startswith(margin) else "" for line in lines]


def _splice(source: bytes, start: int, end: int, new_body: str, indent: str) -> bytes:
    """Port of spike.edit.replace_body over a body byte range (I1 exact)."""
    crlf = source.count(b"\r\n")
    lf_only = source.count(b"\n") - crlf
    ending = "\r\n" if crlf > lf_only else "\n"

    normalized = new_body.replace("\r\n", "\n").replace("\r", "\n")
    # Exact round trip: the body text as inspect returns it (the indexed slice,
    # continuation lines already carry their absolute indentation) is the
    # identity. Any other text is bare dedented code, spliced relative to the
    # body column below. Checked before the relative rule so the two never mix.
    # Raw bytes, NOT normalized: a CR->LF edit inside a string literal is a
    # real change (Codex r3). Byte-identical text is the identity even where
    # the relative rule would have re-indented a multi-line string literal.
    if new_body.encode("utf-8") == source[start:end]:
        return source
    lines = _dedent_keeping_blank(normalized)

    # The body starts after its line's indentation; that indentation is
    # outside the splice and preserved by I1, so the first line inherits the
    # column for free. Continuation lines get the same whitespace prefix —
    # EXCEPT empty lines, which keep ZERO trailing whitespace (bug 0104751;
    # eval/dogfood/oracle.py splice is synced to this exact rule).
    line_start = source.rfind(b"\n", 0, start) + 1
    prefix_ws = source[line_start:start]
    if prefix_ws.strip():
        prefix_ws = indent.encode("utf-8")  # `def f(): pass` style body
    continuation = [
        prefix_ws + line.encode("utf-8") if line else b"" for line in lines[1:]
    ]
    spliced = lines[0].encode("utf-8")
    if continuation:
        eol = ending.encode("utf-8")
        spliced += eol + eol.join(continuation)
    return source[:start] + spliced + source[end:]


def validate(source: bytes, path: str) -> Validation:
    """Port of spike.validate.validate: tolerant reparse, ERROR/MISSING scan."""
    pack = pack_for_path(path)
    if pack is None:
        raise ValueError(f"unsupported language for {path!r}")
    tree = parse_source(pack, path, source)
    errors: list[Range] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            errors.append(Range(node.start_byte, node.end_byte))
        stack.extend(node.children)
    errors.sort(key=lambda r: (r.start_byte, r.end_byte))
    return Validation(ok=not errors, errors=errors)


def _unified_diff(path: str, old: bytes, new: bytes) -> str:
    def lines(data: bytes) -> list[str]:
        # Physical LF only: CRLF, lone CR and Unicode separators stay content.
        parts = data.decode("utf-8", "replace").split("\n")
        return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])

    out: list[str] = []
    for record in difflib.unified_diff(
        lines(old), lines(new), fromfile=path, tofile=f"{path} (after)", n=3
    ):
        out.append(record)
        if not record.endswith("\n"):  # EOF without LF: git needs the marker
            out.append("\n\\ No newline at end of file\n")
    return "".join(out)


def _bytes_changed(old: bytes, new: bytes) -> int:
    """Bytes rewritten/differing (not a length delta).

    Same value as a whole-file byte SequenceMatcher (sum over non-equal
    opcodes of max(i2-i1, j2-j1)), but without its quadratic cost: strip the
    common prefix and suffix, diff the middle by line, and run the byte-level
    matcher only inside each replaced line block. Pure insert/delete blocks
    count their byte length directly.
    """
    if old == new:
        return 0
    limit = min(len(old), len(new))
    head = 0
    while head < limit and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < limit - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    old_mid = old[head : len(old) - tail]
    new_mid = new[head : len(new) - tail]
    old_lines = old_mid.splitlines(keepends=True)
    new_lines = new_mid.splitlines(keepends=True)
    line_matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    total = 0
    for tag, i1, i2, j1, j2 in line_matcher.get_opcodes():
        if tag == "equal":
            continue
        block_old = b"".join(old_lines[i1:i2])
        block_new = b"".join(new_lines[j1:j2])
        if not block_old or not block_new:
            total += max(len(block_old), len(block_new))
            continue
        matcher = difflib.SequenceMatcher(a=block_old, b=block_new, autojunk=False)
        total += sum(
            max(bi2 - bi1, bj2 - bj1)
            for btag, bi1, bi2, bj1, bj2 in matcher.get_opcodes()
            if btag != "equal"
        )
    return total


def _refusal(
    source: bytes,
    error_code: str,
    *,
    candidates: list[dict] | None = None,
    validation: Validation | None = None,
    callers: list[dict] | None = None,
    occurrences: list[int] | None = None,
) -> SpliceResult:
    return SpliceResult(
        ok=False,
        new_source=source,
        validation=validation or Validation(True, []),
        error_code=error_code,
        candidates=candidates or [],
        diff="",
        bytes_changed=0,
        callers=callers or [],
        occurrences=occurrences or [],
    )


def _delete_safety(path: str, source: bytes, sym: dict) -> SpliceResult | None:
    """Refuse whole-line deletes that would also remove unrelated code.

    A merged multi-clause symbol (``BODY_AMBIGUOUS``) can span definitions
    between its clauses, and a pack may report that the target's line carries
    a second statement; both refuse and touch nothing (issue #43). An
    isolated line (trailing comment or ``;`` aside) deletes as before.
    """
    if sym.get("body_status") == BODY_AMBIGUOUS:
        return _refusal(source, "ambiguous_target", candidates=_candidates(path, [sym]))
    peers = getattr(pack_for_path(path), "delete_line_has_peers", None)
    if peers is not None and peers(source, sym["start_byte"], sym["end_byte"]):
        return _refusal(source, "ambiguous_target", candidates=_candidates(path, [sym]))
    return None


def _structural_gate(
    path: str,
    source: bytes | None,
    symbols: list[dict],
    name_path: str,
    revision: str | None,
    indexed_revision: str | None = None,
    *,
    delete: bool = False,
) -> tuple[dict | None, SpliceResult | None]:
    """Resolve and verify both the user's pin and the index's source hash.

    ``delete`` adds the delete-only safety gate (merged clauses, shared lines).
    """
    matches = [s for s in symbols if s["name_path"] == name_path]
    source_revision = _sha(source) if source is not None else None
    candidates = _candidates(path, matches)
    if source_revision is None or indexed_revision not in (None, source_revision):
        return None, _refusal(source or b"", "stale_revision", candidates=candidates)
    if not matches:
        return None, _refusal(source, "unknown_target")
    if len(matches) > 1:
        return None, _refusal(source, "ambiguous_target", candidates=candidates)
    if revision not in (None, source_revision):
        return None, _refusal(source, "stale_revision", candidates=candidates)
    if delete:
        refusal = _delete_safety(path, source, matches[0])
        if refusal is not None:
            return None, refusal
    return matches[0], None


def preview_replace_body(
    repo: Repo,
    path: str,
    name_path: str,
    code: str,
    revision: str | None = None,
    indent: str = "    ",
) -> SpliceResult:
    """Resolve the target, splice ``code``, validate; never mutate anything."""
    indexed_revision, symbols = indexed_outline(repo, path)
    if indexed_revision is None:
        return _refusal(b"", "unindexed_file")
    source = _read_pre_image(repo.root / path)
    sym, refusal = _structural_gate(path, source, symbols, name_path, revision, indexed_revision)
    if refusal is not None:
        return refusal
    refusal = _body_refusal(path, source, sym)
    if refusal is not None:
        return refusal

    new_source = _splice(source, sym["body_start"], sym["body_end"], code, indent)
    validation = validate(new_source, path)
    diff = _unified_diff(path, source, new_source)
    changed = _bytes_changed(source, new_source)
    if not validation.ok:
        return SpliceResult(
            ok=False,
            new_source=new_source,
            validation=validation,
            error_code="syntax_rejected",
            candidates=[],
            diff=diff,
            bytes_changed=changed,
            source_revision=indexed_revision,
        )
    return SpliceResult(
        ok=True,
        new_source=new_source,
        validation=validation,
        error_code=None,
        candidates=[],
        diff=diff,
        bytes_changed=changed,
        source_revision=indexed_revision,
    )


def _store_dir(repo: Repo) -> Path:
    """Directory containing the Ladybug store FILE (the legacy journal home)."""
    return Path(repo.graph.db.database_path).parent


def _store_file(repo: Repo) -> Path:
    """The Ladybug store FILE; its sibling is the per-repo journal (c6d7f84)."""
    return Path(repo.graph.db.database_path)


def _apply_failure(
    result: SpliceResult, error_code: str | None = None,
    check: container_check.CheckResult | None = None,
) -> ApplyResult:
    """Structured refusal carrying the preview's attachments unchanged.

    ``error_code`` overrides the preview's own code for a gate that fails at
    apply time.
    """
    return ApplyResult(
        applied=False,
        validation=result.validation,
        diff=result.diff,
        bytes_changed=result.bytes_changed,
        error_code=result.error_code if error_code is None else error_code,
        candidates=result.candidates,
        callers=result.callers,
        occurrences=result.occurrences,
        check=check,
    )


def _preview_stale(preview: SpliceResult, disk: bytes) -> bool:
    """True when disk bytes differ from the exact source the preview used.

    Call immediately before journaling (m3.md §3.6); a preview without a bound
    revision (foreign/legacy construction) has no exact source to compare and
    is left to its own upstream revision gate.
    """
    return preview.source_revision is not None and _sha(disk) != preview.source_revision


def apply_replace_body(
    repo: Repo,
    path: str,
    name_path: str,
    code: str,
    revision: str | None = None,
    indent: str = "    ",
    *,
    check: bool = False,
) -> ApplyResult:
    """Preview first; on success: journal, atomic write, reindex.

    Refusals never touch disk or the journal and carry the preview's error,
    validation, diff and byte count unchanged (the preview is a promise).
    The disk is re-verified against the preview's exact source immediately
    before journaling (m3.md §3.6): an external edit in the window refuses
    with ``stale_revision`` and leaves the external bytes untouched.
    """
    preview = preview_replace_body(repo, path, name_path, code, revision, indent)
    if not preview.ok:
        return _apply_failure(preview)

    contents = {path: preview.new_source}
    checked = container_check.check_repo(repo.root, contents, contents) if check else None
    if checked is not None and not checked.ok:
        return _apply_failure(preview, "check_failed", checked)

    target = repo.root / path
    pre_image = _read_pre_image(target)
    if pre_image is None or _preview_stale(preview, pre_image):
        return _apply_failure(preview, "stale_revision", checked)
    pre_revision = _sha(pre_image)
    if preview.new_source == pre_image:  # byte-identical: nothing to journal
        return ApplyResult(
            applied=True,
            new_revision=pre_revision,
            validation=preview.validation,
            diff="",
            bytes_changed=0,
            check=checked,
        )
    post_revision = _sha(preview.new_source)
    batch_id = uuid.uuid4().hex
    j: Journal = open_repo_journal(_store_file(repo))
    try:
        record(j, batch_id, path, pre_image, pre_revision, post_revision,
               check_digests=checked.digests if checked else None)
        atomic_write(target, preview.new_source)
        # Incremental indexer: the graph is non-empty, so it takes its per-file
        # transactional path (only the written file + affected importers change).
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


# M3.2 re-export (m3.md §3.2 import surface): the new ops live in write_ops
# to keep both files under the repository's 500-line rule. Imported LAST so
# every helper above is already bound when write_ops imports this module.
from zhao.write_ops import (  # noqa: E402
    apply_batch,
    apply_delete,
    apply_insert_adjacent,
    apply_text_edit,
    preview_batch,
    preview_delete,
    preview_insert_adjacent,
    preview_text_edit,
)
