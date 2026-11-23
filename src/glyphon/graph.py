"""Ladybug schema v1 + store operations (m1.md §3.3, storage.md §3).

Ladybug 0.22.3 quirks (probed): the database path is a FILE (not a directory
as in Kuzu); ``end`` is a reserved column name and ``$end`` a rejected
parameter name (hence end_byte/$end_byte); FTS lives in an extension that
must be LOADed per database open (init_schema handles INSTALL-on-demand).

Source bytes for sig_hash and rule-0 resolution are recovered through the
packs' content-addressed parse cache, keyed by the sha256 this module already
receives/stores (see packs/__init__.py); a hash-verified disk read via
``Graph.root`` is the fallback. If neither is available, sig_hash degrades to
"" and resolve_ref conservatively returns None (precision first).
"""

import hashlib
import posixpath
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import ladybug

from glyphon.packs import (
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    cached_source,
    get_pack,
    parse_source,
)

_ID_MASK = 0x7FFF_FFFF_FFFF_FFFF


@dataclass
class Graph:
    db: ladybug.Database
    conn: ladybug.Connection
    root: Path | None = None  # repo root; set by indexer/activate_repo


def open_graph(path: Path) -> Graph:
    """Open (or create) an embedded Ladybug database; creates the parent dir."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = ladybug.Database(path)
    return Graph(db=db, conn=ladybug.Connection(db))


def _rows(g: Graph, query: str, params: dict | None = None) -> list[list]:
    result = g.conn.execute(query, params or {})
    out = []
    while result.has_next():
        out.append(result.get_next())
    return out


_SCHEMA = (
    "CREATE NODE TABLE IF NOT EXISTS File("
    "path STRING, lang STRING, sha256 STRING, mtime_ns INT64, "
    "indexed_at INT64, PRIMARY KEY(path))",
    "CREATE NODE TABLE IF NOT EXISTS Symbol("
    "id INT64, file STRING, name_path STRING, kind STRING, "
    "start_byte INT64, end_byte INT64, body_start INT64, body_end INT64, "
    "sig_hash STRING, PRIMARY KEY(id))",
    "CREATE NODE TABLE IF NOT EXISTS Ref("
    "id INT64, file STRING, target_name STRING, kind STRING, "
    "start_byte INT64, end_byte INT64, resolved BOOL, PRIMARY KEY(id))",
    "CREATE REL TABLE IF NOT EXISTS DEFINES(FROM File TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS USES(FROM Ref TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS IN_SYMBOL(FROM Ref TO Symbol)",
    "CREATE REL TABLE IF NOT EXISTS IMPORTS(FROM File TO File)",
)


def init_schema(g: Graph) -> None:
    """Create schema v1 + the Symbol.name_path FTS index; idempotent."""
    for stmt in _SCHEMA:
        g.conn.execute(stmt)
    # FTS extension: LOAD first (no network when already installed); INSTALL
    # only as a fallback. Required per database open (probed on 0.22.3).
    try:
        g.conn.execute("LOAD EXTENSION FTS")
    except Exception:
        g.conn.execute("INSTALL FTS")
        g.conn.execute("LOAD EXTENSION FTS")
    try:
        g.conn.execute("CALL CREATE_FTS_INDEX('Symbol', 'symbol_fts', ['name_path'])")
    except Exception as exc:
        if "already exists" not in str(exc):
            raise


def symbol_id(file: str, s: ExtractedSymbol) -> int:
    """Deterministic id (m1.md §3.3): sha256(file:name_path:start_byte)[:8]."""
    digest = hashlib.sha256(f"{file}:{s.name_path}:{s.start_byte}".encode()).digest()
    return int.from_bytes(digest[:8]) & _ID_MASK


def ref_id(file: str, r: ExtractedRef) -> int:
    digest = hashlib.sha256(f"{file}:{r.target_name}:{r.start_byte}".encode()).digest()
    return int.from_bytes(digest[:8]) & _ID_MASK


def _source_for(g: Graph, file: str, digest: str) -> bytes | None:
    source = cached_source(digest)
    if source is not None:
        return source
    if g.root is not None:
        p = g.root / file
        if p.is_file():
            data = p.read_bytes()
            if hashlib.sha256(data).hexdigest() == digest:
                return data
    return None


def _module_to_file(g: Graph, file: str, module: str) -> str | None:
    """Map dotted module to a repo file present in the graph (m1.md §3.5).

    a.b -> a/b.py or a/b/__init__.py, repo-root first then the importing
    file's directory. Relative modules (leading dots) never map in M1.1.
    """
    if not module or module.startswith("."):
        return None
    rel = module.replace(".", "/")
    candidates = [rel + ".py", rel + "/__init__.py"]
    file_dir = posixpath.dirname(file)
    if file_dir:
        candidates += [file_dir + "/" + rel + ".py", file_dir + "/" + rel + "/__init__.py"]
    for cand in candidates:
        if _rows(g, "MATCH (f:File {path: $p}) RETURN f.path", {"p": cand}):
            return cand
    return None


def _ts_module_to_file(g: Graph, file: str, module: str) -> str | None:
    """Map a TS module specifier to a walk-present repo file (m1.2.md §4).

    Relative (./x, ../x): resolve against the importing file's dir, then try
    x.ts, x.tsx, x/index.ts, x/index.tsx. Bare (pkg/sub): repo-root ONLY —
    node_modules is out of scope and never guessed. First present file wins.
    """
    if not module:
        return None
    if module.startswith("./") or module.startswith("../") or module in (".", ".."):
        base = posixpath.dirname(file)
        target = posixpath.normpath(posixpath.join(base, module))
        candidates = [target + ".ts", target + ".tsx", target + "/index.ts", target + "/index.tsx"]
    else:
        candidates = [module + ".ts", module + ".tsx", module + "/index.ts", module + "/index.tsx"]
    for cand in candidates:
        if _rows(g, "MATCH (f:File {path: $p}) RETURN f.path", {"p": cand}):
            return cand
    return None


def _module_mapper(g: Graph, path: str):
    """Pick the module->file mapper for a stored file's language."""
    lang_rows = _rows(g, "MATCH (f:File {path: $p}) RETURN f.lang", {"p": path})
    lang = lang_rows[0][0] if lang_rows else None
    return _ts_module_to_file if lang == "typescript" else _module_to_file


def _imports_edges(g: Graph, path: str, imports: list[ExtractedImport]) -> None:
    mapper = _module_mapper(g, path)
    for imp in imports:
        target = mapper(g, path, imp.module)
        if target is not None:
            g.conn.execute(
                "MATCH (a:File {path: $p}), (b:File {path: $t}) "
                "MERGE (a)-[:IMPORTS]->(b)",
                {"p": path, "t": target},
            )


def replace_file(
    g: Graph,
    path: str,
    lang: str,
    sha256: str,
    mtime_ns: int,
    symbols: list[ExtractedSymbol],
    refs: list[ExtractedRef],
    imports: list[ExtractedImport],
    resolve: Callable[[str, ExtractedRef], int | None],
) -> None:
    """Replace everything stored for one file in ONE transaction (m1.md §3.3).

    Deletes old symbols/refs/edges, inserts new with deterministic ids,
    MERGEd File node, DEFINES, per-ref resolution (USES), IN_SYMBOL, and
    IMPORTS edges for repo-resolvable modules.
    """
    source = _source_for(g, path, sha256)
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        # Refs elsewhere whose USES targets are about to be detached must
        # lose their resolved flag (no flag without an edge, m1.md §3.3).
        conn.execute(
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.file = $f AND r.file <> $f "
            "SET r.resolved = false",
            {"f": path},
        )
        conn.execute("MATCH (s:Symbol {file: $f}) DETACH DELETE s", {"f": path})
        conn.execute("MATCH (r:Ref {file: $f}) DETACH DELETE r", {"f": path})
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        conn.execute(
            "MERGE (f:File {path: $p}) "
            "SET f.lang = $lang, f.sha256 = $sha, f.mtime_ns = $mt, f.indexed_at = $iat",
            {"p": path, "lang": lang, "sha": sha256, "mt": mtime_ns, "iat": time.time_ns()},
        )
        for s in symbols:
            sid = symbol_id(path, s)
            sig_hash = (
                hashlib.sha256(source[s.start_byte : s.body_start]).hexdigest()
                if source is not None
                else ""
            )
            conn.execute(
                "CREATE (s:Symbol {id: $id, file: $f, name_path: $np, kind: $kind, "
                "start_byte: $sb, end_byte: $eb, body_start: $bs, body_end: $be, "
                "sig_hash: $sig})",
                {
                    "id": sid,
                    "f": path,
                    "np": s.name_path,
                    "kind": s.kind,
                    "sb": s.start_byte,
                    "eb": s.end_byte,
                    "bs": s.body_start,
                    "be": s.body_end,
                    "sig": sig_hash,
                },
            )
            conn.execute(
                "MATCH (f:File {path: $p}), (s:Symbol {id: $id}) "
                "MERGE (f)-[:DEFINES]->(s)",
                {"p": path, "id": sid},
            )
        for r in refs:
            rid = ref_id(path, r)
            conn.execute(
                "CREATE (r:Ref {id: $id, file: $f, target_name: $tn, kind: $kind, "
                "start_byte: $sb, end_byte: $eb, resolved: false})",
                {
                    "id": rid,
                    "f": path,
                    "tn": r.target_name,
                    "kind": r.kind,
                    "sb": r.start_byte,
                    "eb": r.end_byte,
                },
            )
            if r.in_symbol is not None:
                for s in symbols:
                    if (
                        s.name_path == r.in_symbol
                        and s.start_byte <= r.start_byte
                        and r.end_byte <= s.end_byte
                    ):
                        conn.execute(
                            "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) "
                            "MERGE (r)-[:IN_SYMBOL]->(s)",
                            {"rid": rid, "sid": symbol_id(path, s)},
                        )
            target = resolve(path, r)
            if target is not None:
                conn.execute(
                    "MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": rid}
                )
                conn.execute(
                    "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) "
                    "MERGE (r)-[:USES]->(s)",
                    {"rid": rid, "sid": target},
                )
        _imports_edges(g, path, imports)
        conn.execute("COMMIT")
    except Exception:
        # Ladybug auto-aborts on statement failure; a bare ROLLBACK then
        # raises "No active transaction" and would mask the root error.
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def remove_file(g: Graph, path: str) -> None:
    """Remove the file node plus its symbols, refs and edges (one txn).

    DETACH DELETE: plain DELETE fails when another file holds an incoming
    IMPORTS edge (m1.md §3.3). Refs in OTHER files that USES-ed the removed
    symbols are reset to resolved=false before their edges disappear.
    """
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        conn.execute(
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.file = $f AND r.file <> $f "
            "SET r.resolved = false",
            {"f": path},
        )
        conn.execute("MATCH (s:Symbol {file: $f}) DETACH DELETE s", {"f": path})
        conn.execute("MATCH (r:Ref {file: $f}) DETACH DELETE r", {"f": path})
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        conn.execute("MATCH (f:File {path: $p}) DETACH DELETE f", {"p": path})
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def resolve_ref(g: Graph, file: str, ref: ExtractedRef) -> int | None:
    """Conservative resolution per m1.md §3.5; symbol id or None.

    Rule 0 (local-binding shadow) needs the file's AST: source bytes are
    recovered via the parse cache keyed by the stored File.sha256 (disk
    fallback, hash-verified). Without source the answer is conservatively
    None — precision first, zero false positives.
    """
    if ref.kind != "call":
        return None
    t = ref.target_name
    if not t or "." in t:
        return None
    frows = _rows(
        g, "MATCH (f:File {path: $p}) RETURN f.lang, f.sha256", {"p": file}
    )
    if not frows:
        return None
    lang, digest = frows[0]
    source = _source_for(g, file, digest)
    if source is None:
        return None
    try:
        pack = get_pack(lang)
    except KeyError:
        return None
    if lang == "python":
        from glyphon.packs.python import analyze_bindings, analyze_imports
    elif lang == "typescript":
        from glyphon.packs.typescript import analyze_bindings, analyze_imports
    else:
        return None  # other languages unresolved at M1.2

    tree = parse_source(pack, file, source)
    bindings = analyze_bindings(tree)
    import_sites = analyze_imports(tree)
    # m1.2.md §5b.3: rule-1 conflict and rule-2 lookup see only imports
    # VISIBLE in the ref's scope chain (module-level + enclosing functions).
    imports = _visible_imports(bindings, import_sites, ref)
    # Rule 0a: any enclosing function scope binds t -> scope-uncertain. A
    # function-local wildcard import binds unknown names (m1.2.md §5b.1).
    for scope in bindings.functions:
        if scope.start_byte <= ref.start_byte < scope.end_byte:
            if t in scope.names or scope.has_star:
                return None
    # Rule 0b: class-body shadow — a ref directly in a class body whose
    # innermost enclosing symbol IS that class (m1.md §3.5). Class scope
    # does not leak into methods (in_symbol would be "C/m", not "C").
    if ref.in_symbol is not None:
        for cs in bindings.classes:
            if (
                cs.start_byte <= ref.start_byte < cs.end_byte
                and ref.in_symbol == cs.name_path
                and t in cs.names
            ):
                return None
    # Rule 0c: module-level rebinding uncertainty (imports are NOT bindings).
    if bindings.module_other.get(t, 0) > 0 or bindings.module_defs.get(t, 0) > 1:
        return None
    # Rule 1: same-file, scope-aware. A candidate's scope path (name_path
    # minus last segment) must be a segment-prefix of the ref's enclosing
    # scope path (both module-level = empty prefix). A method C/helper must
    # not preempt a module-level call's from-import resolution.
    syms = _rows(
        g, "MATCH (s:Symbol) WHERE s.file = $f RETURN s.id, s.name_path", {"f": file}
    )
    ref_scope = ref.in_symbol.rsplit("/", 1)[0] if ref.in_symbol and "/" in ref.in_symbol else ""
    ref_segs = ref_scope.split("/") if ref_scope else []
    eligible: list[int] = []
    for sid, np in syms:
        if np != t and np.rsplit("/", 1)[-1] != t:
            continue
        cand_scope = np.rsplit("/", 1)[0] if "/" in np else ""
        cand_segs = cand_scope.split("/") if cand_scope else []
        if len(cand_segs) <= len(ref_segs) and ref_segs[: len(cand_segs)] == cand_segs:
            eligible.append(sid)
    if len(eligible) == 1:
        # A visible from-import binding t rebinds the name: def + import (or
        # try/except ImportError fallbacks) are ambiguous -> unresolved. A
        # wildcard import (names ["*"]) rebinds ANY name (m1.2.md §5b.1).
        if any(t in imp.names or "*" in imp.names for imp in imports):
            return None
        return eligible[0]
    if len(eligible) > 1:
        return None
    # Rule 2: from-imports map BOUND names -> ORIGINAL source_names; look
    # the original name up in the module's repo file; unique symbol wins.
    mapper = _ts_module_to_file if lang == "typescript" else _module_to_file
    found: set[int] = set()
    for imp in imports:
        if t not in imp.names:
            continue
        idx = imp.names.index(t)
        source_name = imp.source_names[idx] if idx < len(imp.source_names) else t
        target = mapper(g, file, imp.module)
        if target is None:
            continue
        for (sid,) in _rows(
            g,
            "MATCH (s:Symbol) WHERE s.file = $f AND s.name_path = $n RETURN s.id",
            {"f": target, "n": source_name},
        ):
            found.add(sid)
    return next(iter(found)) if len(found) == 1 else None


def _visible_imports(bindings, import_sites, ref: ExtractedRef) -> list[ExtractedImport]:
    """Imports visible in the ref's scope chain (m1.2.md §5b.3).

    A module-level import (no enclosing function scope) is visible everywhere.
    A function-local import is visible only to refs inside that same function
    scope (or nested within it) — a local import in sibling function g must
    not block or feed resolution of a call in f.
    """
    visible: list[ExtractedImport] = []
    for sb, _eb, imp in import_sites:
        enc = None
        for sc in bindings.functions:
            if sc.start_byte <= sb < sc.end_byte:
                if enc is None or sc.start_byte > enc.start_byte:
                    enc = sc  # innermost enclosing function scope
        if enc is None or (enc.start_byte <= ref.start_byte < enc.end_byte):
            visible.append(imp)
    return visible


def set_resolved(g: Graph, ref_id: int, symbol_id: int | None) -> None:
    """Toggle a ref's resolved flag and USES edge (no silent no-ops)."""
    if symbol_id is None:
        g.conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = false", {"rid": ref_id})
        g.conn.execute("MATCH (r:Ref {id: $rid})-[e:USES]->() DELETE e", {"rid": ref_id})
        return
    if not _rows(g, "MATCH (s:Symbol {id: $sid}) RETURN s.id", {"sid": symbol_id}):
        raise ValueError(f"set_resolved: unknown symbol id {symbol_id}")
    g.conn.execute("MATCH (r:Ref {id: $rid}) SET r.resolved = true", {"rid": ref_id})
    g.conn.execute(
        "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) MERGE (r)-[:USES]->(s)",
        {"rid": ref_id, "sid": symbol_id},
    )


def refresh_resolution(
    g: Graph,
    path: str,
    imports: list[ExtractedImport],
    resolve: Callable[[str, ExtractedRef], int | None],
) -> None:
    """Deferred cross-file pass (storage.md §5) over a file's STORED refs.

    The indexer walks files in sorted order, so a from-import target may not
    be indexed yet when replace_file first runs resolution. After all files
    are stored, this re-runs resolution and refreshes IMPORTS edges for each
    written file. One transaction; idempotent.
    """
    conn = g.conn
    conn.execute("BEGIN TRANSACTION")
    try:
        ref_rows = _rows(
            g,
            "MATCH (r:Ref) WHERE r.file = $f "
            "RETURN r.id, r.target_name, r.kind, r.start_byte, r.end_byte",
            {"f": path},
        )
        enclosing: dict[int, str] = {}
        for rid, np in _rows(
            g,
            "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) WHERE r.file = $f "
            "RETURN r.id, s.name_path",
            {"f": path},
        ):
            enclosing[rid] = np
        for rid, tn, kind, sb, eb in ref_rows:
            ref = ExtractedRef(tn, kind, sb, eb, enclosing.get(rid))
            set_resolved(g, rid, resolve(path, ref))
        conn.execute("MATCH (f:File {path: $p})-[e:IMPORTS]->() DELETE e", {"p": path})
        _imports_edges(g, path, imports)
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise