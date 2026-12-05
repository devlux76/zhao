"""Read API (m1.md §3.6): pure reads over an activated Repo.

All file keys are repo-relative posix paths. ``impact`` is a layered BFS over
USES reversed with IN_SYMBOL attribution (M0 semantics): module-level refs
contribute "file:<path>", names dedup at their shortest hop, layers sorted,
depth-bounded. ``search`` uses Ladybug's native FTS over Symbol.name_path.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path

from zhao.graph import Graph, _rows, name_path_map
from zhao.indexer import stale_files
from zhao.edit_guard import compile_errors
from zhao.packs import ATTRIBUTE_REF_KIND, EXTERNAL_REF_KIND, pack_for_path, parse_source
from zhao.state import repo_store_dir
from zhao.store_recovery import StoreLockedError, open_store  # noqa: F401 (re-exported)


DEFAULT_READ_LIMIT = 200
MAX_READ_LIMIT = 2000


@dataclass
class Repo:
    graph: Graph
    root: Path
    # issue #58: set only when activate_repo had to quarantine an unreadable
    # store and rebuild it; {reason, detail, quarantined, previous_version}.
    rebuilt: dict | None = None


def activate_repo(repo: Path, state_dir: Path | None = None) -> Repo:
    """Open/create the repo's graph + schema. Does NOT index (m1.md §3.6).

    Waits bounded (~5s exponential) for the store lock; raises StoreLockedError
    if it stays held (bug 0c93f84). issue #58: a store written by a DIFFERENT
    LadybugDB storage format, or with a corrupted WAL, is a rebuildable cache —
    quarantine it (keeping the per-repo journal), create a fresh store, and
    report the rebuild in ``Repo.rebuilt`` instead of refusing activation.
    """
    repo = Path(repo)
    g, rebuilt = open_store(repo_store_dir(repo, state_dir))
    g.root = repo
    return Repo(graph=g, root=repo, rebuilt=rebuilt)


_SYMBOL_COLS = (
    "s.id, s.file, s.name_path, s.kind, s.start_byte, s.end_byte, "
    "s.body_start, s.body_end, s.sig_hash, s.body_status"
)


def _symbol_dict(row: list) -> dict:
    return {
        "id": row[0],
        "file": row[1],
        "name_path": row[2],
        "kind": row[3],
        "start_byte": row[4],
        "end_byte": row[5],
        "body_start": row[6],
        "body_end": row[7],
        "sig_hash": row[8],
        "body_status": row[9],
    }


def status(repo: Repo) -> dict:
    """{files, symbols, refs, unresolved, external, stale: [paths]}.

    bug 5f38e6d: refs with kind ``external_call`` (Elixir stdlib/dependency
    remote calls) that never resolved are the EXTERNAL bucket, not broken
    calls, and are excluded from ``unresolved``."""
    g = repo.graph
    return {
        "files": _rows(g, "MATCH (f:File) RETURN count(f)")[0][0],
        "symbols": _rows(g, "MATCH (s:Symbol) RETURN count(s)")[0][0],
        "refs": _rows(g, "MATCH (r:Ref) RETURN count(r)")[0][0],
        "unresolved": _rows(
            g,
            "MATCH (r:Ref) WHERE r.resolved = false AND r.kind <> $ext "
            "AND r.kind <> $attr RETURN count(r)",
            {"ext": EXTERNAL_REF_KIND, "attr": ATTRIBUTE_REF_KIND},
        )[0][0],
        # obj.method() / value.attr() calls: not statically resolvable, not broken
        "dynamic": _rows(
            g, "MATCH (r:Ref) WHERE r.resolved = false AND r.kind = $attr RETURN count(r)",
            {"attr": ATTRIBUTE_REF_KIND},
        )[0][0],
        "external": _rows(
            g,
            "MATCH (r:Ref) WHERE r.resolved = false AND r.kind = $ext "
            "RETURN count(r)",
            {"ext": EXTERNAL_REF_KIND},
        )[0][0],
        "stale": stale_files(repo.root, g),
    }


def outline(repo: Repo, file: str) -> list[dict]:
    """Symbols of one file, sorted by start_byte."""
    rows = _rows(
        repo.graph,
        f"MATCH (s:Symbol) WHERE s.file = $f RETURN {_SYMBOL_COLS} ORDER BY s.start_byte",
        {"f": file},
    )
    return [_symbol_dict(r) for r in rows]


def indexed_outline(repo: Repo, file: str) -> tuple[str | None, list[dict]]:
    """Read the revision and its symbol ranges from the same index snapshot."""
    rows = _rows(
        repo.graph,
        f"MATCH (f:File {{path: $f}}) OPTIONAL MATCH (f)-[:DEFINES]->(s:Symbol) "
        f"RETURN f.sha256, {_SYMBOL_COLS} ORDER BY s.start_byte",
        {"f": file},
    )
    if not rows:
        return None, []
    return rows[0][0], [_symbol_dict(r[1:]) for r in rows if r[1] is not None]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_file(repo: Repo, path: str, offset: int = 1, limit: int = 200) -> dict | str:
    """Read a window of ANY repo text file, without consulting the index.

    Returns plain, un-numbered content (byte-faithful chunks page by
    ``offset``/``next_offset``) plus the live on-disk ``revision`` so a
    following ``text_edit`` can pin exactly the bytes read. Refusals are
    error-code strings: missing_file, not_a_file, binary_file.
    """
    target = repo.root / path
    if not target.exists():
        return "missing_file"
    if not target.is_file():
        return "not_a_file"
    data = target.read_bytes()
    if b"\x00" in data:
        return "binary_file"
    text = data.decode("utf-8", "replace")
    lines = text.split("\n")
    start = max(1, offset)
    n = min(max(1, limit), MAX_READ_LIMIT)
    chunk = lines[start - 1 : start - 1 + n]
    truncated = start - 1 + len(chunk) < len(lines)
    return {
        "path": path,
        "revision": _sha(data),
        "offset": start,
        "limit": n,
        "content": "\n".join(chunk),
        "total_lines": len(lines),
        "returned_lines": len(chunk),
        "truncated": truncated,
        "next_offset": start + len(chunk) if truncated else None,
        "size": len(data),
    }


def inspect_symbol(repo: Repo, name_path: str, file: str | None = None) -> dict | None:
    """Full record + sig_hash; None if absent; ValueError on ambiguity (I2)."""
    if file is None:
        rows = _rows(
            repo.graph,
            f"MATCH (s:Symbol) WHERE s.name_path = $n RETURN {_SYMBOL_COLS}",
            {"n": name_path},
        )
    else:
        rows = _rows(
            repo.graph,
            f"MATCH (s:Symbol) WHERE s.name_path = $n AND s.file = $f "
            f"RETURN {_SYMBOL_COLS}",
            {"n": name_path, "f": file},
        )
    if not rows:
        return None
    if len(rows) > 1:
        candidates = ", ".join(sorted({r[1] for r in rows}))
        raise ValueError(
            f"ambiguous symbol {name_path!r}: candidates: {candidates}"
        )
    return _symbol_dict(rows[0])


def _bare_tail(name_path: str, name: str) -> bool:
    """Does bare ``name`` target ``name_path`` beyond its last ``/``-segment?

    Two shapes (bug 4558b2a): a trailing arity segment — ``Mod/name/arity``,
    where the identifier is the second-to-last segment and the last one is
    all digits (the same convention rename uses, src/zhao/rename.py; other
    packs' identifiers cannot be all digits, so their behavior is unchanged)
    — and a dotted module tail — ``A.B.FollowThrough`` matches the bare
    ``FollowThrough``.
    """
    if name_path.endswith("/" + name) or name_path.endswith("." + name):
        return True
    parts = name_path.split("/")
    return len(parts) >= 2 and parts[-2] == name and parts[-1].isdigit()


def _matching_symbols(repo: Repo, name: str) -> list[list]:
    """Exact name_path OR last-segment match across files.

    A bare function name also matches every ``Mod/name/<arity>`` symbol and a
    bare module tail matches dotted modules (``_bare_tail``). Exact name_path
    hits rank first; the rest keep (file, start_byte) order.
    """
    rows = _rows(
        repo.graph,
        f"MATCH (s:Symbol) WHERE s.name_path = $n "
        f"OR s.name_path ENDS WITH $slash OR s.name_path ENDS WITH $dot "
        f"OR s.name_path CONTAINS $mid OR s.name_path STARTS WITH $head "
        f"RETURN {_SYMBOL_COLS} ORDER BY s.file, s.start_byte",
        {
            "n": name,
            "slash": "/" + name,
            "dot": "." + name,
            "mid": "/" + name + "/",
            "head": name + "/",
        },
    )
    exact = [r for r in rows if r[2] == name]
    loose = [r for r in rows if r[2] != name and _bare_tail(r[2], name)]
    return exact + loose


def where(repo: Repo, name: str) -> list[dict]:
    """Exact name_path, last-segment, bare name (every arity) or module tail."""
    return [_symbol_dict(r) for r in _matching_symbols(repo, name)]


def _declaration_head_drops(repo: Repo, rows: list[tuple]) -> set[int]:
    """Row indexes that are a definition's own clause-head name (issue #43).

    Only packs that emit synthetic declaration-head refs (Elixir) expose
    ``is_declaration_head``. Other languages, refs attributed to a different
    symbol, and refs in another file (byte offsets can coincide by accident)
    pass through untouched. A file that is missing or no longer matches its
    indexed revision is never parsed: changed bytes cannot prove which span
    was a head at index time, so filtering them could hide a real caller.
    """
    pending: dict[str, list[int]] = {}
    for i, (ref_file, enc, _sb, _eb, sym_file, sym_np) in enumerate(rows):
        if ref_file != sym_file:
            continue  # a cross-file caller may share an offset by accident
        pack = pack_for_path(sym_file)
        if (
            getattr(pack, "is_declaration_head", None) is None
            or not sym_np.rpartition("/")[2].isdigit()  # only functions have clauses
            or enc not in (sym_np, None)
        ):
            continue
        pending.setdefault(sym_file, []).append(i)
    drops: set[int] = set()
    for f, indexes in pending.items():
        try:
            source = (repo.root / f).read_bytes()
        except OSError:
            continue
        stored = _rows(
            repo.graph, "MATCH (x:File {path: $f}) RETURN x.sha256", {"f": f},
        )
        if not stored or stored[0][0] != hashlib.sha256(source).hexdigest():
            continue
        pack = pack_for_path(f)
        tree = parse_source(pack, f, source)  # once per relevant file
        head = pack.is_declaration_head
        for i in indexes:
            _, _, sb, eb, _, name_path = rows[i]
            if head(tree, sb, eb, name_path):
                drops.add(i)
    return drops


def uses(
    repo: Repo, name_path: str, *, file: str | None = None, exact: bool = False
) -> list[dict]:
    """Resolved refs. File-scoped lookups always match the full name_path.

    Elixir packs also index a synthetic ref on every def clause head (rename
    coverage), so a raw USES query includes the definition itself. Those
    exact declaration-name spans are dropped here (issue #43): a head is
    never a use of its own function, while body recursion, guard calls,
    captures and qualified callers stay.
    """
    if file is not None:
        ids = [r[0] for r in _rows(
            repo.graph,
            "MATCH (s:Symbol {file: $f, name_path: $n}) RETURN s.id",
            {"f": file, "n": name_path},
        )]
    elif exact:
        ids = [r[0] for r in _rows(
            repo.graph, "MATCH (s:Symbol {name_path: $n}) RETURN s.id", {"n": name_path},
        )]
    else:
        ids = [r[0] for r in _matching_symbols(repo, name_path)]
    if not ids:
        return []
    rows = _rows(
        repo.graph,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.id IN $ids "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN r.file, enc.name_path, r.start_byte, r.end_byte, "
        "s.file, s.name_path",
        {"ids": ids},
    )
    drops = _declaration_head_drops(repo, rows)
    hits = [
        {"file": f, "in_symbol": enc, "start_byte": sb, "end_byte": eb,
         "target_file": sym_file, "target": sym_np}
        for i, (f, enc, sb, eb, sym_file, sym_np) in enumerate(rows)
        if i not in drops
    ]
    return sorted(hits, key=lambda h: (h["file"], h["start_byte"]))


def uses_of_definition(repo: Repo, name_path: str, file: str) -> list[dict]:
    """Resolved callers of a definition selected for deletion.

    Packs may identify functions by a repository-wide name. Names scoped to
    a file can repeat elsewhere and should keep their callers separate.
    """
    global_name = getattr(pack_for_path(file), "has_global_function_name", None)
    if global_name is not None and global_name(name_path):
        return uses(repo, name_path, exact=True)
    return uses(repo, name_path, file=file)


def impact(repo: Repo, name_path: str, depth: int, detailed: bool = False) -> list[list]:
    """Layered users-of-users BFS (m1.md §3.6, M0 semantics).

    m1.4 §2.4: frontier name_path->id lookups use graph.name_path_map — one
    scan cached until the next symbol write (ladybug 0.22.3 has no secondary
    indexes, probed) — so BFS layers no longer scan the Symbol table per
    layer. The map returns the exact same id set as the former
    `WHERE s.name_path IN $names` query; layer contents are unchanged.
    """
    g = repo.graph
    by_name = name_path_map(g)
    frontier = list(by_name.get(name_path, []))
    if not frontier:
        return []
    visited = {name_path}
    layers: list[list[str]] = []
    for _ in range(depth):
        rows = _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.id IN $ids "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
            "RETURN r.file, enc.name_path",
            {"ids": frontier},
        )
        users = {enc if enc is not None else f"file:{f}" for f, enc in rows}
        fresh = sorted(users - visited)
        if not fresh:
            break
        if detailed:
            files: dict[str, set] = {}
            for f, enc in rows:
                files.setdefault(enc if enc is not None else f"file:{f}", set()).add(f)
            layers.append([{"name_path": u, "file": sorted(files[u])[0]} for u in fresh])
        else:
            layers.append(fresh)
        visited.update(fresh)
        names = [u for u in fresh if not u.startswith("file:")]
        if not names:
            break
        frontier = [sid for nm in names for sid in by_name.get(nm, [])]
        if not frontier:
            break
    return layers


_FTS_QUERY = "CALL QUERY_FTS_INDEX('Symbol', 'symbol_fts', $q, top := {top}) RETURN *"


def _fts_hits(repo: Repo, q: str, top: int = 20) -> list[dict]:
    """Ranked FTS records for one already-normalized query term."""
    hits = []
    for node, score in _rows(repo.graph, _FTS_QUERY.format(top=int(top)), {"q": q}):
        rec = {k: v for k, v in node.items() if not k.startswith("_")}
        rec["score"] = float(score)
        hits.append(rec)
    return hits


def _graph_hits(repo: Repo, token: str, *, prefix: bool) -> list[dict]:
    """Case-insensitive name_path / last-segment match (FTS fallback).

    Used for digit-bearing identifiers (ladybug's FTS splits digits, so even
    an exact ``u1`` query misses ``u1`` and ``u1*`` matches garbage) and for
    CamelCase names whose fully-spelled wildcard misses in the FTS index.
    """
    where = (
        "lower(s.name_path) STARTS WITH $n OR lower(s.name_path) CONTAINS $seg"
        if prefix
        else "lower(s.name_path) = $n OR lower(s.name_path) ENDS WITH $seg"
    )
    rows = _rows(
        repo.graph,
        f"MATCH (s:Symbol) WHERE {where} "
        f"RETURN {_SYMBOL_COLS} ORDER BY s.file, s.start_byte",
        {"n": token, "seg": "/" + token},
    )
    return [{**_symbol_dict(row), "score": 1.0} for row in rows]


def search(repo: Repo, query: str, limit: int = 20, path: str | None = None) -> list[dict]:
    """Identifier search over Symbol.name_path (m2.md §3.3).

    Tokens are lowercased (capitalized symbols are findable from either
    case). Wildcard prefix expansion applies ONLY to pure-alpha tokens;
    digit-bearing tokens are matched exactly without ``*`` (ladybug splits
    digits and ``u1*`` returns unrelated symbols). Existing FTS behavior for
    prefixes such as ``help`` → ``helper`` and ``parse`` → ``parseURL`` is
    kept as the primary path; exact graph matching is the fallback.
    """
    tokens = [t.strip().lower() for t in query.split()]
    if not tokens:
        return []
    hits: dict[int, dict] = {}

    def add(candidate: dict) -> None:
        sid = candidate.get("id")
        previous = hits.get(sid)
        if previous is None or candidate["score"] > previous["score"]:
            hits[sid] = candidate

    for raw in tokens:
        token = raw.rstrip("*")
        if not token:
            continue
        if any(ch.isdigit() for ch in token):
            for hit in _graph_hits(repo, token, prefix=False):
                add(hit)
            continue
        top = limit if not path else limit * 10  # a path filter needs headroom
        found = _fts_hits(repo, token + "*", top)
        if not found:
            # Some FTS builds miss a fully-spelled CamelCase term under a
            # wildcard but match the bare lowercase term ('service'/'Service').
            found = _fts_hits(repo, token, top)
        if not found:
            found = _graph_hits(repo, token, prefix=True)
        for hit in found:
            add(hit)
    ranked = sorted(hits.values(), key=lambda h: -h["score"])
    if path:
        exact = path.strip("/")  # a directory prefix OR one exact file
        ranked = [h for h in ranked
                  if (f := h.get("file") or "") == exact or f.startswith(exact + "/")]
    return ranked[:limit]


def diagnostics(repo: Repo, file: str, source: bytes | None = None) -> dict:
    """{parse_errors: [ranges via live reparse], unresolved: [ref records],
    external: [ref records]}.

    ``source`` lets a caller reuse the exact bytes it hashed, so the parse
    errors and the returned revision always describe one snapshot. When
    omitted, the live file is read here (normal callers).

    bug 5f38e6d: unresolved refs of kind ``external_call`` (Elixir stdlib/dep
    remote calls) are reported in the separate ``external`` list, and the
    stored dot-free ``target_name`` is printed in name_path format (dots)
    through the language pack's optional ``display_target_name``."""
    parse_errors: list[dict] = []
    pack = pack_for_path(file)
    p = repo.root / file
    if source is None and pack is not None and p.is_file():
        source = p.read_bytes()
    if pack is not None and source is not None:
        tree = pack.parse(source)

        def scan(node) -> None:
            if node.type == "ERROR" or node.is_missing:
                parse_errors.append(
                    {
                        "start_byte": node.start_byte,
                        "end_byte": node.end_byte,
                        "type": node.type,
                    }
                )
            for ch in node.children:
                scan(ch)

        scan(tree.root_node)
        if not parse_errors:  # tree-sitter tolerates what CPython rejects
            parse_errors.extend({"start_byte": a, "end_byte": b, "type": "COMPILE"}
                                for a, b in compile_errors(file, source))
    rows = _rows(
        repo.graph,
        "MATCH (r:Ref) WHERE r.file = $f AND r.resolved = false "
        "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
        "RETURN r.target_name, r.kind, r.start_byte, r.end_byte, enc.name_path",
        {"f": file},
    )
    display = getattr(pack, "display_target_name", None) if pack is not None else None
    unresolved: list[dict] = []
    external: list[dict] = []
    dynamic: list[dict] = []
    for tn, kind, sb, eb, enc in rows:
        rec = {
            "file": file,
            "target_name": display(tn) if display is not None else tn,
            "kind": kind,
            "start_byte": sb,
            "end_byte": eb,
            "in_symbol": enc,
        }
        bucket = {EXTERNAL_REF_KIND: external, ATTRIBUTE_REF_KIND: dynamic}
        bucket.get(kind, unresolved).append(rec)
    return {"parse_errors": parse_errors, "unresolved": unresolved,
            "dynamic": dynamic, "external": external}
