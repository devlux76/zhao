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

from zhao import packs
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

    def execute(self, query, params=None):
        if self.needle is not None and self.needle in query:
            raise _Injected("injected failure")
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
