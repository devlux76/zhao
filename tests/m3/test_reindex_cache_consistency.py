"""db6a7da follow-up (b30e826 regressions): the warm lookup maps and the
parse/extraction caches must stay consistent with the committed store and
with the bytes they are keyed on.

1. A failed replace_file / remove_file must leave the warm maps equal to a
   cold rebuild from the (rolled-back) store.
2. The extraction cache must separate .ts from .tsx (same bytes, different
   grammar, different extraction).
3. A tree-cache hit must still register the source bytes, so a graph without
   a repository root gets a real sig_hash and same-file resolution.
"""

import hashlib

import pytest

from zhao import packs, resolve_analysis
from zhao.graph import (
    _resolve,
    _rows,
    defs_map,
    file_map,
    file_meta_map,
    init_schema,
    open_graph,
    remove_file,
    replace_file,
)
from zhao.packs import extract_cached, get_pack, parse_source

DEP = b"def f():\n    return 1\n"
MAIN = b"from dep import f\n\ndef run():\n    return f()\n"


class _Injected(RuntimeError):
    pass


class _FailingConn:
    """Delegates to the real connection; raises once armed on a statement
    containing ``needle``. ROLLBACK and every other statement pass through."""

    def __init__(self, inner):
        self._inner = inner
        self.needle = None
        self.exc = _Injected  # KeyboardInterrupt probes the BaseException path

    def execute(self, query, params=None):
        if self.needle is not None and self.needle in query:
            raise self.exc("injected failure")
        return self._inner.execute(query, params)

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.fixture
def failing(build_indexed):
    built = build_indexed({"dep.py": DEP, "main.py": MAIN})
    g = built.g
    proxy = _FailingConn(g.conn)
    g.conn = proxy
    try:
        yield built, proxy
    finally:
        g.conn = proxy._inner


def _f_ref(main_bytes: bytes):
    _, refs, _ = extract_cached(get_pack("python"), "main.py", main_bytes)
    return next(r for r in refs if r.target_name == "f")


def _warm_snapshot(g):
    return (
        dict(file_map(g)),
        dict(file_meta_map(g)),
        {k: sorted(v) for k, v in defs_map(g).items()},
    )


def _cold_snapshot(g):
    g._file_cache = g._meta_cache = g._defs_cache = None
    return _warm_snapshot(g)


def test_failed_replace_keeps_warm_maps_consistent(failing):
    built, proxy = failing
    g = built.g
    ref_f = _f_ref(MAIN)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None

    dep = (built.repo / "dep.py").read_bytes()
    symbols, refs, imports = extract_cached(get_pack("python"), "dep.py", dep)
    proxy.needle = "UNWIND range(1, size($ids)) AS i CREATE (s:Symbol"
    with pytest.raises(_Injected):
        replace_file(
            g, "dep.py", "python", hashlib.sha256(dep).hexdigest(), 0,
            symbols, refs, imports, lambda f, r: None,
        )
    proxy.needle = None

    assert _warm_snapshot(g) == _cold_snapshot(g)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None


def test_failed_remove_keeps_warm_maps_consistent(failing):
    built, proxy = failing
    g = built.g
    ref_f = _f_ref(MAIN)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None

    proxy.needle = "(f:File {path: $p}) DETACH DELETE f"
    with pytest.raises(_Injected):
        remove_file(g, "dep.py")
    proxy.needle = None

    assert _warm_snapshot(g) == _cold_snapshot(g)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None


def test_extraction_cache_separates_ts_and_tsx():
    pack = get_pack("typescript")
    src = b"const x = <A>(f);\nimport { g } from './dep';\n// ts-tsx-split\n"
    extract_cached(pack, "w.tsx", src)  # warm the cache with the tsx grammar
    expected = pack.extract(parse_source(pack, "w.ts", src), src)
    assert extract_cached(pack, "w.ts", src) == expected


def test_tree_cache_hit_registers_source(tmp_path):
    pack = get_pack("python")
    src = b"def fn(x):\n    return x\n\ndef caller(x):\n    return fn(x)\n"
    parse_source(pack, "m.py", src)  # tree + source now cached
    packs._SOURCE_CACHE.clear()  # the smaller source cache evicted those bytes
    digest = hashlib.sha256(src).hexdigest()

    tree = parse_source(pack, "m.py", src)  # tree-cache HIT
    assert packs.cached_source(digest) == src

    g = open_graph(tmp_path / "no-root-store")
    init_schema(g)
    assert g.root is None
    symbols, refs, imports = pack.extract(tree, src)
    replace_file(
        g, "m.py", "python", digest, 0, symbols, refs, imports,
        lambda f, r: _resolve.resolve_ref(g, f, r),
    )
    sigs = {r[0]: r[1] for r in _rows(g, "MATCH (s:Symbol) RETURN s.name_path, s.sig_hash")}
    assert sigs["fn"] != ""
    uses = _rows(
        g,
        "MATCH (r:Ref {target_name: 'fn'})-[:USES]->(s:Symbol) RETURN s.name_path",
    )
    assert uses == [["fn"]]


# --- db6a7da round 2 (Codex review of 4715462) -------------------------------

# Identical bytes under .ts and .tsx: the TSX grammar cannot parse the type
# assertion, so the TSX analysis loses `export function g`. The .ts file must
# keep its own analysis (the import edge into dep.ts must survive).
TS_DEP = b"const x = <T>(y);\nexport function g() { return h(); }\nfunction h() { return 1; }\n"
TS_MAIN = b"import { g } from './dep';\nexport function run() { return g(); }\n"


def _ts_ref(path: str, src: bytes, name: str):
    _, refs, _ = extract_cached(get_pack("typescript"), path, src)
    return next(r for r in refs if r.target_name == name and r.kind == "call")


def test_ts_and_tsx_identical_bytes_keep_cold_import_edge(build_indexed):
    built = build_indexed({"dep.ts": TS_DEP, "dep.tsx": TS_DEP, "main.ts": TS_MAIN})
    edges = _rows(
        built.g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.file, r.target_name, s.file, s.name_path",
    )
    assert ["main.ts", "g", "dep.ts", "g"] in edges


def test_ts_and_tsx_identical_bytes_keep_warm_import_edge(build_indexed):
    built = build_indexed({"dep.ts": TS_DEP, "dep.tsx": TS_DEP, "main.ts": TS_MAIN})
    g = built.g
    resolve_analysis._ANALYSIS_CACHE.clear()
    # Warm the digest-keyed analysis cache through the .tsx path first (the
    # ref bytes are identical; only the resolving file's suffix differs).
    _resolve.resolve_ref(g, "dep.tsx", _ts_ref("dep.ts", TS_DEP, "h"))
    ref_g = _ts_ref("main.ts", TS_MAIN, "g")
    assert _resolve.resolve_ref(g, "main.ts", ref_g) is not None


@pytest.mark.parametrize("exc", [_Injected, KeyboardInterrupt])
def test_failed_begin_replace_keeps_warm_maps_consistent(failing, exc):
    built, proxy = failing
    proxy.exc = exc
    g = built.g
    ref_f = _f_ref(MAIN)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None

    dep = (built.repo / "dep.py").read_bytes()
    symbols, refs, imports = extract_cached(get_pack("python"), "dep.py", dep)
    proxy.needle = "BEGIN TRANSACTION"
    with pytest.raises(exc):
        replace_file(
            g, "dep.py", "python", hashlib.sha256(dep).hexdigest(), 0,
            symbols, refs, imports, lambda f, r: None,
        )
    proxy.needle = None

    assert _warm_snapshot(g) == _cold_snapshot(g)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None


@pytest.mark.parametrize("exc", [_Injected, KeyboardInterrupt])
def test_failed_begin_remove_keeps_warm_maps_consistent(failing, exc):
    built, proxy = failing
    proxy.exc = exc
    g = built.g
    ref_f = _f_ref(MAIN)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None

    proxy.needle = "BEGIN TRANSACTION"
    with pytest.raises(exc):
        remove_file(g, "dep.py")
    proxy.needle = None

    assert _warm_snapshot(g) == _cold_snapshot(g)
    assert _resolve.resolve_ref(g, "main.py", ref_f) is not None


def test_extraction_cache_hit_registers_source(tmp_path):
    pack = get_pack("python")
    src = b"def fn(x):\n    return x\n\ndef caller(x):\n    return fn(x)\n"
    extract_cached(pack, "m.py", src)  # extraction now cached
    packs._SOURCE_CACHE.clear()  # the source bytes were evicted
    digest = hashlib.sha256(src).hexdigest()

    symbols, refs, imports = extract_cached(pack, "m.py", src)  # extraction-cache HIT
    assert packs.cached_source(digest) == src

    g = open_graph(tmp_path / "no-root-store-2")
    init_schema(g)
    assert g.root is None
    replace_file(
        g, "m.py", "python", digest, 0, symbols, refs, imports,
        lambda f, r: _resolve.resolve_ref(g, f, r),
    )
    sigs = {r[0]: r[1] for r in _rows(g, "MATCH (s:Symbol) RETURN s.name_path, s.sig_hash")}
    assert sigs["fn"] != ""
    uses = _rows(
        g, "MATCH (r:Ref {target_name: 'fn'})-[:USES]->(s:Symbol) RETURN s.name_path",
    )
    assert uses == [["fn"]]
