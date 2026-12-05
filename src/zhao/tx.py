"""Unified repository transactions: pack-free and structural edits."""

from __future__ import annotations

import itertools
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from zhao import committer, journal, nav, paths, plugins, store, tx_commit
from zhao.nav import Repo
from zhao.plugins import PackRegistry
from zhao.sdk import BODY_AMBIGUOUS, BODY_EMPTY, BODY_OK, whole_word_ranges
from zhao.tx_commit import PlannedWrite, error_envelope

Overlay = Mapping[str, bytes]  # rel path -> staged bytes (a transaction's view of a file)

_SYMBOL_QUERY = (
    "MATCH (s:Symbol) WHERE s.file = $file "
    "RETURN s.id, s.file, s.name_path, s.kind, s.start_byte, s.end_byte, "
    "s.body_start, s.body_end, s.body_status, coalesce(s.signature, '') ORDER BY s.start_byte"
)
_SYMBOL_KEYS = (
    "id", "file", "name_path", "kind", "start_byte", "end_byte",
    "body_start", "body_end", "body_status", "signature",
)
_VALID_POSITIONS = ("before", "after", "first_in_body", "last_in_body")
_MISSING = object()


def _invalid_input(message: str, **extra: Any) -> dict[str, Any]:
    return error_envelope("invalid_input", message, **extra)


def _field_error(key: str, kind: str, path: str | None) -> dict[str, Any]:
    extra: dict[str, Any] = {"field": key}
    if path is not None:
        extra["path"] = path
    return _invalid_input(f"batch edit field {key!r} must be a {kind}", **extra)


def _require_str(
    edit: Mapping[str, Any],
    key: str,
    default: Any = _MISSING,
    *,
    path: str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Return a string field without coercing; None keeps the default."""
    if key in edit:
        value = edit[key]
    elif default is not _MISSING:
        value = default
    else:
        return None, _field_error(key, "string", path)
    if value is None:
        if default is not _MISSING:
            return default, None
        return None, _field_error(key, "string", path)
    if not isinstance(value, str):
        return None, _field_error(key, "string", path)
    return value, None


def _require_bool(
    edit: Mapping[str, Any],
    key: str,
    default: bool = False,
    *,
    path: str | None = None,
) -> tuple[bool | None, dict[str, Any] | None]:
    """Return a real boolean field; strings/ints/None are refused."""
    if key not in edit:
        return default, None
    value = edit[key]
    if not isinstance(value, bool):
        return None, _field_error(key, "boolean", path)
    return value, None


def _detect_eol(source: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in source else b"\n"


def _line_end_exclusive(source: bytes, end_byte: int) -> int:
    """Normalize a possibly newline-inclusive pack ``end_byte``.

    Packs MAY include the trailing newline in ``end_byte`` (SDK contract). For
    line-boundary math we need the index of the newline itself, so subtract one
    when the byte before ``end_byte`` is already a newline.
    """
    if end_byte > 0 and source[end_byte - 1 : end_byte] == b"\n":
        return end_byte - 1
    return end_byte


def _dedent_keeping_blank(text: str) -> str:
    lines = text.splitlines(keepends=True)
    margins: list[str] = []
    for line in lines:
        stripped = line.lstrip(" \t")
        if stripped and stripped not in ("\n", "\r\n", "\r"):
            margins.append(line[: len(line) - len(stripped)])
    if not margins:
        return text
    common = margins[0]
    for m in margins[1:]:
        i = 0
        limit = min(len(common), len(m))
        while i < limit and common[i] == m[i]:
            i += 1
        common = common[:i]
        if not common:
            return text
    n = len(common)
    return "".join(
        line.lstrip(" \t") if not line.strip()
        else (line[n:] if line.startswith(common) else line)
        for line in lines
    )


def _norm_lines(text: str) -> list[bytes]:
    return _dedent_keeping_blank(text).replace("\r\n", "\n").replace("\r", "\n").encode("utf-8").split(b"\n")


def _splice_body(
    source: bytes, start: int, end: int, code: str, unit: str
) -> tuple[int, bytes]:
    raw = code.encode("utf-8")
    if raw == source[start:end]:
        return start, raw
    eol = _detect_eol(source)
    line_start = source.rfind(b"\n", 0, start) + 1
    prefix_ws = source[line_start:start]
    lines = _norm_lines(code)
    if prefix_ws.strip():
        def_ws = prefix_ws[: len(prefix_ws) - len(prefix_ws.lstrip(b" \t"))]
        unit_b = unit.encode("utf-8")
        if sum(1 for line in lines if line) > 1:
            trim = start
            while trim > line_start and source[trim - 1 : trim] in (b" ", b"\t"):
                trim -= 1
            body = eol.join(
                def_ws + unit_b + line if line else b"" for line in lines
            )
            return trim, eol + body
        prefix_ws = def_ws + unit_b
    return start, eol.join(
        [lines[0], *(prefix_ws + line if line else b"" for line in lines[1:])]
    )


def _indent_block(code: str, prefix_ws: bytes, eol: bytes) -> bytes:
    lines = _norm_lines(code)
    while lines and lines[-1] == b"":
        lines.pop()
    return eol.join(prefix_ws + line if line else b"" for line in lines) + eol


def _apply_splices(
    rel: str, source: bytes, splices: list[tuple[int, int, bytes]]
) -> tuple[bytes | None, dict[str, Any] | None]:
    ordered = sorted(splices, key=lambda item: (item[0], item[1]))
    for (ps, pe, _), (cs, ce, _) in itertools.pairwise(ordered):
        if pe > cs or (ps == pe == cs == ce):
            return None, error_envelope("overlap_conflict", f"overlapping edits in {rel!r}", path=rel, ranges=[[ps, pe], [cs, ce]])
    buf = source
    for s, e, repl in reversed(ordered):
        buf = buf[:s] + repl + buf[e:]
    return buf, None


# --- graph & symbol resolution helpers -------------------------------------


def _load_symbols(repo: Repo, rel: str) -> list[dict[str, Any]]:
    return [dict(zip(_SYMBOL_KEYS, row)) for row in store.rows(repo.store, _SYMBOL_QUERY, {"file": rel})]


def _overlay_symbols(rel: str, source: bytes, pack: Any) -> list[dict[str, Any]]:
    extraction = store.extract_cached(pack, rel, source)
    ordered = sorted(extraction.symbols, key=lambda sym: sym.start_byte)
    return [
        {
            "id": -(i + 1), "file": rel, "name_path": sym.name_path, "kind": sym.kind,
            "start_byte": sym.start_byte, "end_byte": sym.end_byte,
            "body_start": sym.body_start, "body_end": sym.body_end,
            "body_status": sym.body_status, "signature": sym.signature or "",
        }
        for i, sym in enumerate(ordered)
    ]


def _resolve_symbol(
    rel: str, syms: list[dict[str, Any]], pack: Any, name_path: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    matches = [s for s in syms if s["name_path"] == name_path]
    if not matches:
        matches = [s for s in syms if pack.matches_bare_name(s["name_path"], name_path)]
    if not matches:
        return None, error_envelope("unknown_target", f"symbol {name_path!r} not found in {rel!r}", path=rel, name_path=name_path)
    if len(matches) > 1:
        return None, error_envelope("ambiguous_target", f"symbol {name_path!r} is ambiguous in {rel!r}", path=rel, candidates=[s["name_path"] for s in matches])
    return matches[0], None


def _load_verified_structural(
    repo: Repo, rel: str, disk_path: Path, reg: PackRegistry, revision: str | None,
    overlay: Overlay | None = None,
) -> tuple[tuple[bytes, str, list[dict[str, Any]], Any] | None, dict[str, Any] | None]:
    pack = plugins.pack_for_path(rel, reg)
    if pack is None:
        suffix = Path(rel).suffix
        return None, error_envelope("unsupported_language", f"no language pack is installed for {suffix!r}", path=rel, suffix=suffix)
    if overlay is not None and rel in overlay:
        source = overlay[rel]
        live_rev = journal.sha256_bytes(source)
        if revision is not None and revision != live_rev:
            return None, error_envelope("stale_revision", f"{rel!r} revision does not match pinned revision", path=rel, revision=live_rev)
        return (source, live_rev, _overlay_symbols(rel, source, pack), pack), None
    meta = store.file_map(repo.store).get(rel)
    if meta is None:
        if not disk_path.is_file():
            return None, error_envelope("missing_file", f"{rel!r} is not on disk", path=rel)
        return None, error_envelope("unindexed_file", f"{rel!r} is not indexed", path=rel)
    try:
        source = disk_path.read_bytes()
    except OSError:
        return None, error_envelope("stale_revision", f"{rel!r} is missing or unreadable on disk", path=rel, indexed_revision=meta[0])
    live_rev = journal.sha256_bytes(source)
    if live_rev != meta[0]:
        return None, error_envelope("stale_revision", f"{rel!r} changed on disk since it was indexed", path=rel, revision=live_rev, indexed_revision=meta[0])
    if revision is not None and revision != live_rev:
        return None, error_envelope("stale_revision", f"{rel!r} revision does not match pinned revision", path=rel, revision=live_rev)
    return (source, live_rev, _load_symbols(repo, rel), pack), None


def _load_verified_text(
    repo: Repo, rel: str, disk_path: Path, revision: str | None,
    overlay: Overlay | None = None,
) -> tuple[tuple[bytes, str] | None, dict[str, Any] | None]:
    if overlay is not None and rel in overlay:
        source = overlay[rel]
        live_rev = journal.sha256_bytes(source)
        if revision is not None and revision != live_rev:
            return None, error_envelope("stale_revision", f"{rel!r} revision does not match pinned revision", path=rel, revision=live_rev)
        return (source, live_rev), None
    meta = store.file_map(repo.store).get(rel)
    try:
        source = disk_path.read_bytes()
    except OSError:
        if meta is not None:
            return None, error_envelope("stale_revision", f"{rel!r} was indexed but is missing on disk", path=rel, indexed_revision=meta[0])
        return None, error_envelope("missing_file", f"{rel!r} is not on disk", path=rel)
    live_rev = journal.sha256_bytes(source)
    if revision is None:
        if meta is not None and meta[0] != live_rev:
            return None, error_envelope("stale_revision", f"{rel!r} changed on disk since it was indexed", path=rel, revision=live_rev, indexed_revision=meta[0])
    elif revision != live_rev:
        return None, error_envelope("stale_revision", f"{rel!r} revision does not match pinned revision", path=rel, revision=live_rev)
    return (source, live_rev), None


# --- per-op splice planners ------------------------------------------------


def _plan_text_edit_splices(
    rel: str, source: bytes, find: str, replace: str, replace_all: bool
) -> tuple[list[tuple[int, int, bytes]] | None, dict[str, Any] | None]:
    fb, rb = find.encode("utf-8"), replace.encode("utf-8")
    if not fb:
        return None, error_envelope("unknown_target", "empty find pattern", path=rel)
    offsets: list[int] = []
    pos, step = 0, len(fb) if replace_all else 1
    while (idx := source.find(fb, pos)) != -1:
        offsets.append(idx)
        pos = idx + step
    if not offsets:
        return None, error_envelope("unknown_target", f"text pattern not found in {rel!r}", path=rel)
    if not replace_all and len(offsets) > 1:
        return None, error_envelope("ambiguous_match", f"text pattern matched {len(offsets)} times in {rel!r}", path=rel, occurrences=offsets)
    return [(off, off + len(fb), rb) for off in offsets], None


def _plan_replace_body_splices(
    rel: str, source: bytes, syms: list[dict[str, Any]], pack: Any,
    name_path: str, code: str, include_signature: bool, indent: str | None,
) -> tuple[list[tuple[int, int, bytes]] | None, dict[str, Any] | None]:
    sym, err = _resolve_symbol(rel, syms, pack, name_path)
    if err is not None or sym is None:
        return None, err
    status = sym["body_status"]
    if status == BODY_AMBIGUOUS:
        return None, error_envelope("ambiguous_target", f"symbol {name_path!r} has an ambiguous body", path=rel, candidates=[sym["name_path"]])
    if not include_signature:
        if status == BODY_EMPTY:
            return None, error_envelope("empty_body", f"symbol {name_path!r} has an empty body", path=rel, candidates=[sym["name_path"]])
        if status != BODY_OK:
            return None, error_envelope("stale_revision", f"symbol {name_path!r} has unexpected body_status {status!r}", path=rel)
        start, end = sym["body_start"], sym["body_end"]
    else:
        start, end = sym["start_byte"], sym["end_byte"]
    unit = pack.default_indent if indent is None else indent
    body_start, replacement = _splice_body(source, start, end, code, unit)
    return [(body_start, end, replacement)], None


def _plan_insert_adjacent_splices(
    rel: str, source: bytes, syms: list[dict[str, Any]], pack: Any,
    name_path: str, position: str, code: str,
    extra_existing: set[str] | None = None,
) -> tuple[list[tuple[int, int, bytes]] | None, dict[str, Any] | None]:
    if position not in _VALID_POSITIONS:
        return None, error_envelope("unknown_target", f"invalid insert position {position!r}", path=rel, name_path=name_path)
    sym, err = _resolve_symbol(rel, syms, pack, name_path)
    if err is not None or sym is None:
        return None, err
    existing = {s["name_path"] for s in syms} | set(extra_existing or ())
    eol = _detect_eol(source)
    code_bytes = _dedent_keeping_blank(code).encode("utf-8")
    extracted = pack.extract(pack.parse(rel, code_bytes), code_bytes)
    def_line_start = source.rfind(b"\n", 0, sym["start_byte"]) + 1
    def_ws = source[def_line_start : sym["start_byte"]]
    if def_ws.strip():
        def_ws = b""

    if position in ("before", "after"):
        if not extracted.symbols:
            return None, error_envelope("unknown_target", "sibling insertion requires at least one symbol definition", path=rel, name_path=name_path)
        scope = pack.sibling_scope(sym["name_path"])
        for ns in extracted.symbols:
            full = f"{scope}/{ns.name_path}" if scope else ns.name_path
            if full in existing:
                return None, error_envelope("collision", f"symbol {full!r} already exists in {rel!r}", path=rel)
        block = _indent_block(code, def_ws, eol)
        if position == "before":
            return [(def_line_start, def_line_start, block + eol)], None
        nl = source.find(b"\n", _line_end_exclusive(source, sym["end_byte"]))
        if nl != -1:
            return [(nl + 1, nl + 1, eol + block)], None
        return [(len(source), len(source), (eol if source.endswith(eol) else eol + eol) + block)], None

    status = sym["body_status"]
    if status == BODY_EMPTY:
        return None, error_envelope("empty_body", f"symbol {name_path!r} has an empty body", path=rel, candidates=[sym["name_path"]])
    if status == BODY_AMBIGUOUS:
        return None, error_envelope("ambiguous_target", f"symbol {name_path!r} has an ambiguous body", path=rel, candidates=[sym["name_path"]])
    if status != BODY_OK:
        return None, error_envelope("stale_revision", f"symbol {name_path!r} has unexpected body_status {status!r}", path=rel)
    for ns in extracted.symbols:
        full = f"{sym['name_path']}/{ns.name_path}"
        if full in existing:
            return None, error_envelope("collision", f"symbol {full!r} already exists in {rel!r}", path=rel)
    body_line_start = source.rfind(b"\n", 0, sym["body_start"]) + 1
    body_ws = source[body_line_start : sym["body_start"]]
    inline_body = bool(body_ws.strip())
    indent_ws = def_ws + pack.default_indent.encode("utf-8") if inline_body else body_ws
    block = _indent_block(code, indent_ws, eol)
    if position == "first_in_body":
        if inline_body:
            trim = body_line_start + len(body_ws.rstrip(b" \t"))
            return [(trim, sym["body_start"], eol + block + indent_ws)], None
        return [(body_line_start, body_line_start, block)], None
    if inline_body and _line_end_exclusive(source, sym["body_end"]) == sym["body_end"]:
        trim = body_line_start + len(body_ws.rstrip(b" \t"))
        nl = source.find(b"\n", sym["body_end"])
        stop = nl + 1 if nl != -1 else len(source)
        existing_body = source[sym["body_start"] : sym["body_end"]]
        expanded = eol + indent_ws + existing_body + eol + block
        return [(trim, stop, expanded)], None
    if _line_end_exclusive(source, sym["body_end"]) != sym["body_end"]:
        return [(sym["body_end"], sym["body_end"], block)], None
    nl = source.find(b"\n", _line_end_exclusive(source, sym["body_end"]))
    if nl != -1:
        return [(nl + 1, nl + 1, block)], None
    return [(len(source), len(source), eol + block)], None


def _inserted_name_paths(
    rel: str, syms: list[dict[str, Any]], pack: Any,
    name_path: str, position: str, code: str,
) -> set[str]:
    """Name paths a planned insertion adds, for later batch collision checks."""
    sym = next((s for s in syms if s["name_path"] == name_path), None)
    if sym is None:
        sym = next(
            (s for s in syms if pack.matches_bare_name(s["name_path"], name_path)),
            None,
        )
    if sym is None:
        return set()
    code_bytes = _dedent_keeping_blank(code).encode("utf-8")
    extracted = pack.extract(pack.parse(rel, code_bytes), code_bytes)
    if position in ("before", "after"):
        scope = pack.sibling_scope(sym["name_path"])
        return {
            f"{scope}/{ns.name_path}" if scope else ns.name_path
            for ns in extracted.symbols
        }
    return {f"{sym['name_path']}/{ns.name_path}" for ns in extracted.symbols}


def _plan_delete_splices(
    repo: Repo, rel: str, source: bytes, syms: list[dict[str, Any]],
    pack: Any, reg: PackRegistry, name_path: str, force: bool,
) -> tuple[list[tuple[int, int, bytes]] | None, dict[str, Any] | None]:
    sym, err = _resolve_symbol(rel, syms, pack, name_path)
    if err is not None or sym is None:
        return None, err
    if sym["body_status"] == BODY_AMBIGUOUS:
        return None, error_envelope("ambiguous_target", f"symbol {name_path!r} has an ambiguous body", path=rel, candidates=[sym["name_path"]])
    tree = store.parse_cached(pack, rel, source)
    if pack.delete_line_has_peers(tree, source, sym["start_byte"], sym["end_byte"]):
        return None, error_envelope("ambiguous_target", f"symbol {name_path!r} shares its line with sibling declarations", path=rel, candidates=[sym["name_path"]])
    if not force:
        sb, eb = sym["start_byte"], sym["end_byte"]
        callers = [
            c for c in nav.uses_of_definition(repo, sym["name_path"], rel, pack_registry=reg)
            if not (c["file"] == rel and sb <= c["start_byte"] and c["end_byte"] <= eb)
        ]
        if callers:
            return None, error_envelope("has_callers", f"symbol {name_path!r} still has {len(callers)} caller(s)", path=rel, callers=callers)
    eol = _detect_eol(source)
    line_start = source.rfind(b"\n", 0, sym["start_byte"]) + 1
    nl = source.find(b"\n", _line_end_exclusive(source, sym["end_byte"]))
    stop = nl + 1 if nl != -1 else len(source)
    start = line_start
    double_eol = eol + eol
    if start >= len(double_eol) and source[start - len(double_eol) : start] == double_eol:
        start -= len(eol)
    return [(start, stop, b"")], None


def _plan_create_file(
    repo: Repo, path: str, content: Any, overwrite: bool,
    revision: str | None = None, overlay: Overlay | None = None,
) -> tuple[PlannedWrite | None, dict[str, Any] | None]:
    try:
        rel, disk_path = paths.resolve_target(repo.root, path)
    except paths.OutsideRepoError as exc:
        return None, error_envelope("outside_active_root", str(exc), path=path)
    if not isinstance(content, (str, bytes)):
        return None, error_envelope("unknown_target", "create_file content must be a string", path=rel)
    pre_image: bytes | None = None
    expected_revision: str | None = None
    if overlay is not None and rel in overlay:
        if not overwrite:
            return None, error_envelope("already_exists", f"{rel!r} already exists", path=rel)
        pre_image = overlay[rel]
        expected_revision = journal.sha256_bytes(pre_image)
        if revision is not None and revision != expected_revision:
            return None, error_envelope("stale_revision", f"{rel!r} revision does not match pinned revision", path=rel, revision=expected_revision)
    elif disk_path.exists():
        if disk_path.is_dir():
            return None, error_envelope("write_failed", f"{rel!r} is a directory", path=rel)
        if not overwrite:
            return None, error_envelope("already_exists", f"{rel!r} already exists", path=rel)
        try:
            pre_image = disk_path.read_bytes()
        except OSError as exc:
            return None, error_envelope("write_failed", f"cannot read existing target {rel!r}: {exc}", path=rel)
        live_rev = journal.sha256_bytes(pre_image)
        meta = store.file_map(repo.store).get(rel)
        if meta is not None and meta[0] != live_rev:
            return None, error_envelope(
                "stale_revision", f"{rel!r} changed on disk since it was indexed",
                path=rel, revision=live_rev, indexed_revision=meta[0],
            )
        if revision is not None and revision != live_rev:
            return None, error_envelope(
                "stale_revision", f"{rel!r} revision does not match pinned revision",
                path=rel, revision=live_rev,
            )
        expected_revision = live_rev
    elif revision is not None:
        return None, error_envelope(
            "stale_revision", f"{rel!r} revision does not match pinned revision",
            path=rel, revision=None,
        )
    post_image = content.encode("utf-8") if isinstance(content, str) else content
    return PlannedWrite(rel, pre_image, post_image, expected_revision=expected_revision), None


def _run_structural(
    repo: Repo, path: str, revision: str | None, apply: bool, check: bool,
    pack_registry: PackRegistry | None,
    planner: Callable[[str, bytes, list[dict[str, Any]], Any, PackRegistry], tuple[list[tuple[int, int, bytes]] | None, dict[str, Any] | None]],
    *,
    read_names: Sequence[str] = (),
) -> dict[str, Any]:
    with store.read_view(repo.store):
        reg = plugins.registry() if pack_registry is None else pack_registry
        snap = store.current_snapshot(repo.store)
        base_gen = ((snap.gen if snap is not None else repo.store._gen) if read_names else None)
        epoch = repo.store.epoch
        try:
            rel, disk_path = paths.resolve_target(repo.root, path)
        except paths.OutsideRepoError as exc:
            return error_envelope("outside_active_root", str(exc), path=path)
        loaded, err = _load_verified_structural(repo, rel, disk_path, reg, revision)
        if err is not None or loaded is None:
            return err  # type: ignore[return-value]
        source, live_rev, syms, pack = loaded
        splices, err = planner(rel, source, syms, pack, reg)
        if err is not None or splices is None:
            return err  # type: ignore[return-value]
        post, err = _apply_splices(rel, source, splices)
        if err is not None or post is None:
            return err  # type: ignore[return-value]
        plan = PlannedWrite(rel, source, post, expected_revision=live_rev)
    return tx_commit.commit_plan(
        repo, [plan], apply=apply, check=check, pack_registry=reg, extra={"revision": live_rev},
        base_gen=base_gen, read_names=read_names, expected_epoch=epoch,
    )


# --- public transaction API ------------------------------------------------


def create_file(
    repo: Repo, path: str, content: str | bytes, *,
    overwrite: bool = False, revision: str | None = None,
    apply: bool = False, check: bool = False,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Create a new file (or overwrite when ``overwrite=True``)."""
    with store.read_view(repo.store):
        reg = plugins.registry() if pack_registry is None else pack_registry
        plan, err = _plan_create_file(repo, path, content, overwrite, revision=revision)
        if err is not None or plan is None:
            return err  # type: ignore[return-value]
    return tx_commit.commit_plan(repo, [plan], apply=apply, check=check, pack_registry=reg)


def text_edit(
    repo: Repo, path: str, find: str, replace: str, *,
    revision: str | None = None, replace_all: bool = False,
    apply: bool = False, check: bool = False, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Pack-free exact literal replacement with self-contained revision pinning."""
    with store.read_view(repo.store):
        reg = plugins.registry() if pack_registry is None else pack_registry
        try:
            rel, disk_path = paths.resolve_target(repo.root, path)
        except paths.OutsideRepoError as exc:
            return error_envelope("outside_active_root", str(exc), path=path)
        loaded, err = _load_verified_text(repo, rel, disk_path, revision)
        if err is not None or loaded is None:
            return err  # type: ignore[return-value]
        source, live_rev = loaded
        splices, err = _plan_text_edit_splices(rel, source, find, replace, replace_all)
        if err is not None or splices is None:
            return err  # type: ignore[return-value]
        post, err = _apply_splices(rel, source, splices)
        if err is not None or post is None:
            return err  # type: ignore[return-value]
        plan = PlannedWrite(rel, source, post, expected_revision=live_rev)
    return tx_commit.commit_plan(repo, [plan], apply=apply, check=check, pack_registry=reg, extra={"revision": live_rev})


def replace_body(
    repo: Repo, path: str, name_path: str, code: str, *,
    revision: str | None = None, include_signature: bool = False, indent: str | None = None,
    apply: bool = False, check: bool = False, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Replace a symbol's body (or full definition when ``include_signature=True``)."""
    return _run_structural(
        repo, path, revision, apply, check, pack_registry,
        lambda rel, src, syms, pack, _reg: _plan_replace_body_splices(rel, src, syms, pack, name_path, code, include_signature, indent),
    )


def insert_adjacent(
    repo: Repo, path: str, name_path: str, position: str, code: str, *,
    revision: str | None = None, apply: bool = False, check: bool = False,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Insert code adjacent to or inside a symbol."""
    return _run_structural(
        repo, path, revision, apply, check, pack_registry,
        lambda rel, src, syms, pack, _reg: _plan_insert_adjacent_splices(rel, src, syms, pack, name_path, position, code),
    )


def delete(
    repo: Repo, path: str, name_path: str, *,
    revision: str | None = None, force: bool = False,
    apply: bool = False, check: bool = False, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Delete a symbol guarded by peer-declaration and caller checks."""
    return _run_structural(
        repo, path, revision, apply, check, pack_registry,
        lambda rel, src, syms, pack, reg: _plan_delete_splices(repo, rel, src, syms, pack, reg, name_path, force),
        read_names=() if force else (committer.leaf(name_path),),
    )


def plan_batch(
    repo: Repo, edits: Sequence[Mapping[str, Any]], *,
    path: str | None = None, revision: str | None = None,
    pack_registry: PackRegistry | None = None, overlay: Overlay | None = None,
) -> tuple[list[PlannedWrite], list[str], dict[str, Any] | None]:
    """Plan a heterogeneous batch against disk plus an optional staged overlay; writes nothing."""
    with store.read_view(repo.store):
        if not edits:
            return [], [], error_envelope("empty_batch", "edit batch is empty")
        reg = plugins.registry() if pack_registry is None else pack_registry

        grouped: dict[str, tuple[Path, list[Mapping[str, Any]]]] = {}
        for edit in edits:
            raw_path, perr = _require_str(edit, "path", default=path)
            if perr is not None:
                return [], [], perr
            if raw_path is None:
                return [], [], error_envelope("unknown_target", "batch edit is missing 'path'")
            try:
                rel, disk_path = paths.resolve_target(repo.root, raw_path)
            except paths.OutsideRepoError as exc:
                return [], [], error_envelope("outside_active_root", str(exc), path=raw_path)
            grouped.setdefault(rel, (disk_path, []))[1].append(edit)

        plans: list[PlannedWrite] = []
        introduced: dict[str, set[str]] = {}
        deleted_names: list[str] = []
        for rel, (disk_path, file_edits) in grouped.items():
            pin: str | None = revision
            for e in file_edits:
                rv, rerr = _require_str(e, "revision", default=None, path=rel)
                if rerr is not None:
                    return [], [], rerr
                if rv is not None:
                    if pin is not None and pin != rv:
                        return [], [], error_envelope("stale_revision", f"conflicting revision pins for {rel!r}", path=rel)
                    pin = rv
            if any(e.get("op") == "create_file" for e in file_edits):
                if len(file_edits) > 1:
                    return [], [], error_envelope("overlap_conflict", f"create_file cannot be combined with other edits on {rel!r}", path=rel)
                overwrite, oerr = _require_bool(file_edits[0], "overwrite", path=rel)
                if oerr is not None:
                    return [], [], oerr
                plan, err = _plan_create_file(
                    repo, rel, file_edits[0].get("content", ""),
                    overwrite, revision=pin, overlay=overlay,
                )
                if err is not None or plan is None:
                    return [], [], err  # type: ignore[return-value]
                plans.append(plan)
                continue

            needs_structural = any(e.get("op") in ("replace_body", "insert_adjacent", "delete") for e in file_edits)

            syms: list[dict[str, Any]] = []
            pack: Any = None
            if needs_structural:
                loaded_s, err = _load_verified_structural(repo, rel, disk_path, reg, pin, overlay=overlay)
                if err is not None or loaded_s is None:
                    return [], [], err  # type: ignore[return-value]
                source, live_rev, syms, pack = loaded_s
            else:
                loaded_t, err = _load_verified_text(repo, rel, disk_path, pin, overlay=overlay)
                if err is not None or loaded_t is None:
                    return [], [], err  # type: ignore[return-value]
                source, live_rev = loaded_t

            file_splices: list[tuple[int, int, bytes]] = []
            for e in file_edits:
                op = e.get("op")
                if op == "text_edit":
                    find, ferr = _require_str(e, "find", path=rel)
                    if ferr is not None:
                        return [], [], ferr
                    replace, rerr = _require_str(e, "replace", path=rel)
                    if rerr is not None:
                        return [], [], rerr
                    replace_all, berr = _require_bool(e, "replace_all", path=rel)
                    if berr is not None:
                        return [], [], berr
                    sp, err = _plan_text_edit_splices(rel, source, find, replace, replace_all)
                elif op == "replace_body":
                    np, nperr = _require_str(e, "name_path", path=rel)
                    if nperr is not None:
                        return [], [], nperr
                    body_code, cerr = _require_str(e, "code", path=rel)
                    if cerr is not None:
                        return [], [], cerr
                    include_sig, sigerr = _require_bool(e, "include_signature", path=rel)
                    if sigerr is not None:
                        return [], [], sigerr
                    sp, err = _plan_replace_body_splices(rel, source, syms, pack, np, body_code, include_sig, e.get("indent"))
                elif op == "insert_adjacent":
                    np, nperr = _require_str(e, "name_path", path=rel)
                    if nperr is not None:
                        return [], [], nperr
                    pos, poserr = _require_str(e, "position", path=rel)
                    if poserr is not None:
                        return [], [], poserr
                    new_code, cerr = _require_str(e, "code", path=rel)
                    if cerr is not None:
                        return [], [], cerr
                    sp, err = _plan_insert_adjacent_splices(
                        rel, source, syms, pack, np, pos, new_code,
                        extra_existing=introduced.get(rel),
                    )
                    if err is None and sp is not None:
                        introduced.setdefault(rel, set()).update(
                            _inserted_name_paths(rel, syms, pack, np, pos, new_code)
                        )
                elif op == "delete":
                    np, nperr = _require_str(e, "name_path", path=rel)
                    if nperr is not None:
                        return [], [], nperr
                    force, ferr = _require_bool(e, "force", path=rel)
                    if ferr is not None:
                        return [], [], ferr
                    sp, err = _plan_delete_splices(repo, rel, source, syms, pack, reg, np, force)
                    if err is None and sp is not None and not force:
                        dsym, _ = _resolve_symbol(rel, syms, pack, np)
                        if dsym is not None:
                            deleted_names.append(dsym["name_path"].rsplit("/", 1)[-1])
                else:
                    return [], [], error_envelope("unknown_target", f"unknown batch operation {op!r}", path=rel)
                if err is not None or sp is None:
                    return [], [], err  # type: ignore[return-value]
                file_splices.extend(sp)

            post, err = _apply_splices(rel, source, file_splices)
            if err is not None or post is None:
                return [], [], err  # type: ignore[return-value]
            plans.append(PlannedWrite(rel, source, post, expected_revision=live_rev))

        if deleted_names:
            post_by_rel = {plan.path: plan.post_image for plan in plans}
            for name in dict.fromkeys(deleted_names):
                for target_rel, post in post_by_rel.items():
                    hits = whole_word_ranges(post, name)
                    if hits:
                        return [], [], error_envelope(
                            "has_callers",
                            f"batch delete of {name!r} is still referenced in {target_rel!r}",
                            path=target_rel,
                            name_path=name,
                            callers=[
                                {"file": target_rel, "start_byte": s, "end_byte": e}
                                for s, e in hits
                            ],
                        )

    return plans, deleted_names, None


def apply_batch(
    repo: Repo, edits: Sequence[Mapping[str, Any]], *,
    path: str | None = None, revision: str | None = None,
    apply: bool = False, check: bool = False, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Atomically apply a heterogeneous single- or multi-file batch of edits."""
    with store.read_view(repo.store):
        snap = store.current_snapshot(repo.store)
        plans, deleted, err = plan_batch(
            repo, edits, path=path, revision=revision, pack_registry=pack_registry
        )
        if err is not None:
            return err
        # A batch that deletes symbols depends on the callers of those names; carry the
        # same write-skew guard (base generation + read names) as the ``delete`` tool.
        base_gen = (
            (snap.gen if snap is not None else repo.store._gen) if deleted else None
        )
        epoch = repo.store.epoch
    reg = plugins.registry() if pack_registry is None else pack_registry
    return tx_commit.commit_plan(
        repo, plans, apply=apply, check=check, pack_registry=reg,
        base_gen=base_gen, read_names=deleted, expected_epoch=epoch,
    )


__all__ = ["Overlay", "apply_batch", "create_file", "delete", "insert_adjacent", "plan_batch", "replace_body", "text_edit"]
