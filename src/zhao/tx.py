"""Unified repository transactions: pack-free and structural edits."""

from __future__ import annotations

import itertools
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from zhao import journal, nav, paths, plugins, store, tx_commit
from zhao.nav import Repo
from zhao.plugins import PackRegistry
from zhao.sdk import BODY_AMBIGUOUS, BODY_EMPTY, BODY_OK, CALL_REF_KIND
from zhao.tx_commit import PlannedWrite, error_envelope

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


def _detect_eol(source: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in source else b"\n"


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


def _splice_body(source: bytes, start: int, end: int, code: str, unit: str) -> bytes:
    raw = code.encode("utf-8")
    if raw == source[start:end]:
        return raw
    eol = _detect_eol(source)
    line_start = source.rfind(b"\n", 0, start) + 1
    prefix_ws = source[line_start:start]
    inline = bool(prefix_ws.strip())
    if prefix_ws.strip():
        def_ws = prefix_ws[: len(prefix_ws) - len(prefix_ws.lstrip(b" \t"))]
        prefix_ws = def_ws + unit.encode("utf-8")
    lines = _norm_lines(code)
    block = eol.join([lines[0], *(prefix_ws + line if line else b"" for line in lines[1:])])
    return (eol if inline else b"") + block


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
    repo: Repo, rel: str, disk_path: Path, reg: PackRegistry, revision: str | None
) -> tuple[tuple[bytes, str, list[dict[str, Any]], Any] | None, dict[str, Any] | None]:
    pack = plugins.pack_for_path(rel, reg)
    if pack is None:
        suffix = Path(rel).suffix
        return None, error_envelope("unsupported_language", f"no language pack is installed for {suffix!r}", path=rel, suffix=suffix)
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
    repo: Repo, rel: str, disk_path: Path, revision: str | None
) -> tuple[tuple[bytes, str] | None, dict[str, Any] | None]:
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
    return [(start, end, _splice_body(source, start, end, code, unit))], None


def _plan_insert_adjacent_splices(
    rel: str, source: bytes, syms: list[dict[str, Any]], pack: Any,
    name_path: str, position: str, code: str,
) -> tuple[list[tuple[int, int, bytes]] | None, dict[str, Any] | None]:
    if position not in _VALID_POSITIONS:
        return None, error_envelope("unknown_target", f"invalid insert position {position!r}", path=rel, name_path=name_path)
    sym, err = _resolve_symbol(rel, syms, pack, name_path)
    if err is not None or sym is None:
        return None, err
    existing = {s["name_path"] for s in syms}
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
        nl = (
            sym["end_byte"] - 1
            if source[sym["end_byte"] - 1 : sym["end_byte"]] == b"\n"
            else source.find(b"\n", sym["end_byte"])
        )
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
    if inline_body:
        body = source[sym["body_start"] : sym["body_end"]]
        return [
            (
                sym["body_start"],
                sym["body_end"],
                eol + indent_ws + body + eol + block.removesuffix(eol),
            )
        ], None
    if sym["body_end"] > 0 and source[sym["body_end"] - 1 : sym["body_end"]] == b"\n":
        return [(sym["body_end"], sym["body_end"], block)], None
    nl = source.find(b"\n", sym["body_end"])
    if nl != -1:
        return [(nl + 1, nl + 1, block)], None
    return [(len(source), len(source), eol + block)], None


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
    scan_from = (
        sym["end_byte"] - 1
        if source[sym["end_byte"] - 1 : sym["end_byte"]] == b"\n"
        else sym["end_byte"]
    )
    nl = source.find(b"\n", scan_from)
    stop = nl + 1 if nl != -1 else len(source)
    start = line_start
    double_eol = eol + eol
    if start >= len(double_eol) and source[start - len(double_eol) : start] == double_eol:
        start -= len(eol)
    return [(start, stop, b"")], None


def _plan_create_file(
    repo: Repo, path: str, content: Any, overwrite: bool, revision: str | None = None
) -> tuple[PlannedWrite | None, dict[str, Any] | None]:
    try:
        rel, disk_path = paths.resolve_target(repo.root, path)
    except paths.OutsideRepoError as exc:
        return None, error_envelope("outside_active_root", str(exc), path=path)
    if not isinstance(content, (str, bytes)):
        return None, error_envelope("unknown_target", "create_file content must be a string", path=rel)
    pre_image: bytes | None = None
    live_rev: str | None = None
    if disk_path.exists():
        if disk_path.is_dir():
            return None, error_envelope("write_failed", f"{rel!r} is a directory", path=rel)
        if not overwrite:
            return None, error_envelope("already_exists", f"{rel!r} already exists", path=rel)
        loaded, err = _load_verified_text(repo, rel, disk_path, revision)
        if err is not None or loaded is None:
            return None, err
        pre_image, live_rev = loaded
    elif revision is not None:
        return None, error_envelope(
            "stale_revision", f"{rel!r} does not exist at the pinned revision", path=rel
        )
    post_image = content.encode("utf-8") if isinstance(content, str) else content
    return PlannedWrite(rel, pre_image, post_image, expected_revision=live_rev), None


def _run_structural(
    repo: Repo, path: str, revision: str | None, apply: bool, check: bool,
    pack_registry: PackRegistry | None,
    planner: Callable[[str, bytes, list[dict[str, Any]], Any, PackRegistry], tuple[list[tuple[int, int, bytes]] | None, dict[str, Any] | None]],
) -> dict[str, Any]:
    with repo.store.lock:
        reg = plugins.registry() if pack_registry is None else pack_registry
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
        return tx_commit.commit_plan(repo, [plan], apply=apply, check=check, pack_registry=reg, extra={"revision": live_rev})


# --- public transaction API ------------------------------------------------


def create_file(
    repo: Repo, path: str, content: str | bytes, *,
    overwrite: bool = False, apply: bool = False, check: bool = False,
    pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Create a new file (or overwrite when ``overwrite=True``)."""
    with repo.store.lock:
        reg = plugins.registry() if pack_registry is None else pack_registry
        plan, err = _plan_create_file(repo, path, content, overwrite)
        if err is not None or plan is None:
            return err  # type: ignore[return-value]
        return tx_commit.commit_plan(repo, [plan], apply=apply, check=check, pack_registry=reg)


def text_edit(
    repo: Repo, path: str, find: str, replace: str, *,
    revision: str | None = None, replace_all: bool = False,
    apply: bool = False, check: bool = False, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Pack-free exact literal replacement with self-contained revision pinning."""
    with repo.store.lock:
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
    )


def _apply_batch_locked(
    repo: Repo, edits: Sequence[Mapping[str, Any]], *,
    path: str | None = None, revision: str | None = None,
    apply: bool = False, check: bool = False, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Atomically apply a heterogeneous single- or multi-file batch of edits."""
    if not edits:
        return error_envelope("empty_batch", "edit batch is empty")
    if revision is not None and not isinstance(revision, str):
        return error_envelope("stale_revision", "revision pin must be a string")
    reg = plugins.registry() if pack_registry is None else pack_registry

    grouped: dict[str, tuple[Path, list[Mapping[str, Any]]]] = {}
    for edit in edits:
        if not isinstance(edit, Mapping):
            return error_envelope("unknown_target", "each batch edit must be an object")
        for field in ("find", "replace", "code", "name_path", "position"):
            if field in edit and not isinstance(edit[field], str):
                return error_envelope(
                    "unknown_target", f"batch edit field {field!r} must be a string"
                )
        if "indent" in edit and edit["indent"] is not None and not isinstance(edit["indent"], str):
            return error_envelope("unknown_target", "batch edit field 'indent' must be a string")
        if "revision" in edit and edit["revision"] is not None and not isinstance(edit["revision"], str):
            return error_envelope("stale_revision", "batch revision pin must be a string")
        if "path" in edit and not isinstance(edit["path"], str):
            return error_envelope("unknown_target", "batch edit field 'path' must be a string")
        raw_path = edit.get("path", path)
        if not raw_path:
            return error_envelope("unknown_target", "batch edit is missing 'path'")
        try:
            rel, disk_path = paths.resolve_target(repo.root, str(raw_path))
        except paths.OutsideRepoError as exc:
            return error_envelope("outside_active_root", str(exc), path=str(raw_path))
        grouped.setdefault(rel, (disk_path, []))[1].append(edit)

    plans: list[PlannedWrite] = []
    deleted_symbols: list[tuple[str, str, Any]] = []
    original_sources: dict[str, bytes] = {}
    proposed_sources: dict[str, bytes] = {}
    for rel, (disk_path, file_edits) in grouped.items():
        pin: str | None = revision
        for edit in file_edits:
            edit_pin = edit.get("revision")
            if edit_pin is not None:
                if pin is not None and pin != edit_pin:
                    return error_envelope("stale_revision", f"conflicting revision pins for {rel!r}", path=rel)
                pin = edit_pin
        if any(e.get("op") == "create_file" for e in file_edits):
            if len(file_edits) > 1:
                return error_envelope("overlap_conflict", f"create_file cannot be combined with other edits on {rel!r}", path=rel)
            plan, err = _plan_create_file(
                repo, rel, file_edits[0].get("content", ""),
                bool(file_edits[0].get("overwrite", False)), pin,
            )
            if err is not None or plan is None:
                return err  # type: ignore[return-value]
            plans.append(plan)
            continue

        needs_structural = any(e.get("op") in ("replace_body", "insert_adjacent", "delete") for e in file_edits)

        syms: list[dict[str, Any]] = []
        pack: Any = None
        if needs_structural:
            loaded_s, err = _load_verified_structural(repo, rel, disk_path, reg, pin)
            if err is not None or loaded_s is None:
                return err  # type: ignore[return-value]
            source, live_rev, syms, pack = loaded_s
        else:
            loaded_t, err = _load_verified_text(repo, rel, disk_path, pin)
            if err is not None or loaded_t is None:
                return err  # type: ignore[return-value]
            source, live_rev = loaded_t
        original_sources[rel] = source

        file_splices: list[tuple[int, int, bytes]] = []
        inserted_names: set[str] = set()
        for e in file_edits:
            op = e.get("op")
            if op == "text_edit":
                sp, err = _plan_text_edit_splices(rel, source, e.get("find", ""), e.get("replace", ""), bool(e.get("replace_all", False)))
            elif op == "replace_body":
                sp, err = _plan_replace_body_splices(rel, source, syms, pack, e.get("name_path", ""), e.get("code", ""), bool(e.get("include_signature", False)), e.get("indent"))
            elif op == "insert_adjacent":
                name_path = e.get("name_path", "")
                position = e.get("position", "")
                code = e.get("code", "")
                sp, err = _plan_insert_adjacent_splices(rel, source, syms, pack, name_path, position, code)
                if err is None and sp is not None:
                    target, target_err = _resolve_symbol(rel, syms, pack, name_path)
                    if target_err is not None or target is None:
                        return target_err  # type: ignore[return-value]
                    code_bytes = _dedent_keeping_blank(code).encode("utf-8")
                    inserted = pack.extract(pack.parse(rel, code_bytes), code_bytes)
                    scope = (
                        pack.sibling_scope(target["name_path"])
                        if position in ("before", "after")
                        else target["name_path"]
                    )
                    names = {
                        f"{scope}/{item.name_path}" if scope else item.name_path
                        for item in inserted.symbols
                    }
                    collisions = names & inserted_names
                    if collisions:
                        name = sorted(collisions)[0]
                        return error_envelope(
                            "collision", f"symbol {name!r} is inserted more than once in {rel!r}",
                            path=rel,
                        )
                    inserted_names.update(names)
            elif op == "delete":
                name_path = e.get("name_path", "")
                target, target_err = _resolve_symbol(rel, syms, pack, name_path)
                if target_err is not None or target is None:
                    return target_err  # type: ignore[return-value]
                sp, err = _plan_delete_splices(repo, rel, source, syms, pack, reg, name_path, bool(e.get("force", False)))
                if err is None and sp is not None:
                    deleted_symbols.append(
                        (rel, pack.rename_identifier(target["name_path"]), pack)
                    )
            else:
                return error_envelope("unknown_target", f"unknown batch operation {op!r}", path=rel)
            if err is not None or sp is None:
                return err  # type: ignore[return-value]
            file_splices.extend(sp)

        post, err = _apply_splices(rel, source, file_splices)
        if err is not None or post is None:
            return err  # type: ignore[return-value]
        proposed_sources[rel] = post
        plans.append(PlannedWrite(rel, source, post, expected_revision=live_rev))

    for deleted_rel, deleted_name, deleted_pack in deleted_symbols:
        for caller_rel, proposed in proposed_sources.items():
            caller_pack = plugins.pack_for_path(caller_rel, reg)
            if caller_pack is None:
                continue
            old_source = original_sources[caller_rel]
            old_bytes = old_source
            new_bytes = proposed
            old_refs = deleted_pack.extract(
                deleted_pack.parse(caller_rel, old_bytes), old_bytes
            ).refs if caller_pack is deleted_pack else caller_pack.extract(
                caller_pack.parse(caller_rel, old_bytes), old_bytes
            ).refs
            new_refs = caller_pack.extract(
                caller_pack.parse(caller_rel, new_bytes), new_bytes
            ).refs
            old_count = sum(
                1 for ref in old_refs
                if ref.kind == CALL_REF_KIND and ref.target_name == deleted_name
            )
            new_count = sum(
                1 for ref in new_refs
                if ref.kind == CALL_REF_KIND and ref.target_name == deleted_name
            )
            if new_count > old_count:
                return error_envelope(
                    "has_callers",
                    f"proposed batch adds a caller to deleted symbol {deleted_name!r}",
                    path=deleted_rel,
                    callers=[{"file": caller_rel, "target_name": deleted_name}],
                )

    return tx_commit.commit_plan(repo, plans, apply=apply, check=check, pack_registry=reg)


def apply_batch(
    repo: Repo, edits: Sequence[Mapping[str, Any]], *,
    path: str | None = None, revision: str | None = None,
    apply: bool = False, check: bool = False, pack_registry: PackRegistry | None = None,
) -> dict[str, Any]:
    """Atomically apply a heterogeneous single- or multi-file batch of edits."""
    with repo.store.lock:
        return _apply_batch_locked(
            repo, edits, path=path, revision=revision, apply=apply, check=check,
            pack_registry=pack_registry,
        )


__all__ = ["apply_batch", "create_file", "delete", "insert_adjacent", "replace_body", "text_edit"]
