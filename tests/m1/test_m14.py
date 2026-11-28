"""M1.4 write-path performance tests — docs/specs/m1.4.md.

Covers: bulk cold path (COPY) on an EMPTY graph with shape identity vs the
per-file transactional path; per-file path kept for non-empty graphs;
content hash skip; File.size storage + old-store migration; impact name_path map
invalidation on writes.

Hermetic: tmp_path repos/stores only; no network. Existing frozen tests are
untouched; this file only ADDS cases.
"""

import hashlib
import os
import subprocess

import pytest

from zhao import bulk as bulk_mod
from zhao.graph import (
    Graph,
    init_schema,
    open_graph,
    remove_file,
    replace_file,
    resolve_ref,
)
from zhao.indexer import (
    IndexReport,
    _index_per_file,
    _walk_stats,
    index_repo,
    stale_files,
)
from zhao.packs import get_pack
from zhao.read import Repo, impact, inspect_symbol, outline, uses, where
from m1.conftest import CORPUS_TOTALS, RESOLVABLE_REFS, UNRESOLVED_REFS, rows


# --- helpers ----------------------------------------------------------------


def _open(store_path):
    g = open_graph(store_path)
    init_schema(g)
    return g


def _uses_tuples(g):
    return sorted(
        rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) "
            "RETURN r.file, r.target_name, s.file, s.name_path",
        )
    )


def _dump(g):
    """Full deterministic graph content (timestamps excluded: wall-clock)."""
    return {
        "files": sorted(
            rows(g, "MATCH (f:File) RETURN f.path, f.lang, f.sha256, f.mtime_ns, f.size")
        ),
        "symbols": sorted(
            rows(
                g,
                "MATCH (s:Symbol) RETURN s.id, s.file, s.name_path, s.kind, "
                "s.start_byte, s.end_byte, s.body_start, s.body_end, s.sig_hash",
            )
        ),
        "refs": sorted(
            rows(
                g,
                "MATCH (r:Ref) RETURN r.id, r.file, r.target_name, r.kind, "
                "r.start_byte, r.end_byte, r.resolved",
            )
        ),
        "defines": sorted(
            rows(g, "MATCH (f:File)-[:DEFINES]->(s:Symbol) RETURN f.path, s.id")
        ),
        "in_symbol": sorted(
            rows(g, "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) RETURN r.id, s.id")
        ),
        "uses": sorted(rows(g, "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.id, s.id")),
        "imports": sorted(
            rows(g, "MATCH (a:File)-[:IMPORTS]->(b:File) RETURN a.path, b.path")
        ),
    }


def _chain_repo(root, n):
    """Mini cross-file from-import chain (gen_repo shape, small): each file
    defines fn_k_0..fn_k_2; fn_k_2 calls fn_{k-1}_0 via from-import (k > 0);
    fn_k_0 calls fn_k_1; fn_k_1 calls fn_k_2. All refs statically resolvable."""
    root.mkdir(parents=True, exist_ok=True)
    for k in range(n):
        lines = []
        if k > 0:
            lines.append(f"from mod_{k - 1:03d} import fn_{k - 1}_0")
        lines.append(f"def fn_{k}_0(x):")
        lines.append(f"    return fn_{k}_1(x) + {k}")
        lines.append("")
        lines.append(f"def fn_{k}_1(x):")
        lines.append(f"    return fn_{k}_2(x) + {k}")
        lines.append("")
        lines.append(f"def fn_{k}_2(x):")
        if k > 0:
            lines.append(f"    return fn_{k - 1}_0(x) + {k}")
        else:
            lines.append(f"    return x + {k}")
        lines.append("")
        (root / f"mod_{k:03d}.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return root


def _resolution_invariants(g):
    resolved = {r[0] for r in rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN r.id")}
    with_uses = {r[0] for r in rows(g, "MATCH (r:Ref)-[:USES]->() RETURN DISTINCT r.id")}
    assert resolved == with_uses
    assert rows(g, "MATCH ()-[e:USES]->() RETURN count(e)")[0][0] == rows(
        g, "MATCH (:Ref)-[e:USES]->(:Symbol) RETURN count(e)"
    )[0][0]


# --- bulk cold path: dispatch + shape identity ------------------------------


def test_bulk_used_on_empty_graph(proj, store_path, monkeypatch):
    calls = []
    orig = bulk_mod.bulk_index

    def spy(*a, **k):
        calls.append(a[1])
        return orig(*a, **k)

    monkeypatch.setattr(bulk_mod, "bulk_index", spy)
    g = _open(store_path)
    report = index_repo(proj, g)
    assert len(calls) == 1
    assert report.indexed == 4
    # second run: non-empty graph ⇒ per-file path, bulk NOT called again
    report2 = index_repo(proj, g)
    assert len(calls) == 1
    assert report2.skipped == 4


def test_bulk_shape_identity_canonical(proj, tmp_path):
    ga = _open(tmp_path / "bulk")
    index_repo(proj, ga)  # empty ⇒ bulk
    gb = _open(tmp_path / "perfile")
    _index_per_file(proj, gb, _walk_stats(proj), {})  # same repo, per-file path
    assert _dump(ga) == _dump(gb)
    assert _uses_tuples(ga) == _uses_tuples(gb)
    _resolution_invariants(ga)
    # sampled read-API identity
    ra, rb = Repo(graph=ga, root=proj), Repo(graph=gb, root=proj)
    for nm in ("helper", "Calc/double", "main", "twin", "shadow"):
        assert where(ra, nm) == where(rb, nm)
        assert uses(ra, nm) == uses(rb, nm)
        assert impact(ra, nm, 3) == impact(rb, nm, 3)
    assert outline(ra, "pkg/core.py") == outline(rb, "pkg/core.py")
    assert inspect_symbol(ra, "helper") == inspect_symbol(rb, "helper")


def test_bulk_shape_identity_chain(tmp_path):
    repo = _chain_repo(tmp_path / "repo", 40)
    ga = _open(tmp_path / "bulk")
    ra = index_repo(repo, ga)
    gb = _open(tmp_path / "perfile")
    rb = _index_per_file(repo, gb, _walk_stats(repo), {})
    assert isinstance(ra, IndexReport) and isinstance(rb, IndexReport)
    assert (ra.indexed, ra.symbols, ra.refs, ra.unresolved) == (
        rb.indexed, rb.symbols, rb.refs, rb.unresolved
    )
    assert ra.unresolved == 0  # every chain ref statically resolvable
    assert _dump(ga) == _dump(gb)
    assert _uses_tuples(ga) == _uses_tuples(gb)
    repo_a, repo_b = Repo(graph=ga, root=repo), Repo(graph=gb, root=repo)
    for k in range(0, 40, 7):
        nm = f"fn_{k}_0"
        assert where(repo_a, nm) == where(repo_b, nm)
        assert uses(repo_a, nm) == uses(repo_b, nm)
        assert impact(repo_a, nm, 3) == impact(repo_b, nm, 3)


def test_bulk_canonical_ground_truth(proj, store_path):
    g = _open(store_path)
    report = index_repo(proj, g)  # empty ⇒ bulk
    assert report.indexed == CORPUS_TOTALS["files"]
    assert report.symbols == CORPUS_TOTALS["symbols"]
    assert report.refs == CORPUS_TOTALS["refs"]
    assert report.unresolved == CORPUS_TOTALS["unresolved"]
    for rf, tn, ins, tf, tnp in RESOLVABLE_REFS:
        hit = rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.file = $rf AND r.target_name = $tn "
            "RETURN s.file, s.name_path",
            {"rf": rf, "tn": tn},
        )
        assert hit == [[tf, tnp]], (rf, tn, hit)
    for rf, tn, ins in UNRESOLVED_REFS:
        assert rows(
            g,
            "MATCH (r:Ref)-[:IN_SYMBOL]->(e:Symbol) "
            "WHERE r.file = $rf AND r.target_name = $tn AND e.name_path = $ins "
            "RETURN r.resolved",
            {"rf": rf, "tn": tn, "ins": ins},
        ) == [[False]]
    _resolution_invariants(g)


def test_bulk_ts_ground_truth(tsproj, store_path):
    g = _open(store_path)
    report = index_repo(tsproj, g)  # empty ⇒ bulk (TypeScript pack)
    assert report.indexed == 4
    assert report.unresolved == 4
    assert rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)")[0][0] == 3
    assert _uses_tuples(g) == [
        ["app.ts", "helper", "util.ts", "helper"],
        ["app.ts", "helper", "util.ts", "helper"],
        ["util.ts", "helper", "util.ts", "helper"],
    ]
    _resolution_invariants(g)


def test_bulk_tolerates_bad_syntax(proj_nogit, store_path):
    (proj_nogit / "bad.py").write_bytes(b"def broken(:\nnonexistent()\n")
    g = _open(store_path)
    report = index_repo(proj_nogit, g)  # must not raise (tolerant extraction)
    assert report.indexed == 5
    assert rows(g, "MATCH (f:File {path: 'bad.py'}) RETURN count(f)")[0][0] == 1


def test_mixed_state_keeps_per_file(proj, store_path, monkeypatch):
    calls = []
    orig = bulk_mod.bulk_index
    monkeypatch.setattr(
        bulk_mod, "bulk_index", lambda *a, **k: calls.append(1) or orig(*a, **k)
    )
    g = _open(store_path)
    index_repo(proj, g)  # bulk
    # a graph with stored state must never be bulk-overwritten
    (proj / "extra.py").write_bytes(b"from pkg.core import helper\n\ndef go():\n    return helper(9)\n")
    subprocess.run(["git", "add", "extra.py"], cwd=proj, check=True, capture_output=True)
    report = index_repo(proj, g)
    assert len(calls) == 1  # bulk not called again
    assert report.indexed == 1
    assert rows(
        g, "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.file = 'extra.py' "
        "RETURN s.file, s.name_path"
    ) == [["pkg/core.py", "helper"]]


# --- File.size + content hash skip -----------------------------------------


def test_file_size_stored_bulk_and_perfile(proj, tmp_path):
    ga = _open(tmp_path / "bulk")
    index_repo(proj, ga)
    gb = _open(tmp_path / "perfile")
    _index_per_file(proj, gb, _walk_stats(proj), {})
    for g in (ga, gb):
        stored = {r[0]: r[1] for r in rows(g, "MATCH (f:File) RETURN f.path, f.size")}
        for rel, data in rows(g, "MATCH (f:File) RETURN f.path, f.sha256"):
            assert stored[rel] == (proj / rel).stat().st_size


def test_skip_does_not_reparse_unchanged_files(proj, store_path, monkeypatch):
    g = _open(store_path)
    index_repo(proj, g)

    def unexpected_parse(*args):
        pytest.fail("unchanged source was reparsed")

    monkeypatch.setattr("zhao.indexer.parse_source", unexpected_parse)
    report = index_repo(proj, g)
    assert report.indexed == 0 and report.skipped == 4


def test_mtime_change_same_content_still_skips(proj, store_path):
    g = _open(store_path)
    index_repo(proj, g)
    st = (proj / "app.py").stat()
    os.utime(proj / "app.py", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    report = index_repo(proj, g)
    assert report.indexed == 0  # hash matches ⇒ skip (correctness anchor)
    assert report.skipped == 4


def test_same_mtime_size_content_change_is_reindexed(proj, store_path, fixture_sources):
    g = _open(store_path)
    index_repo(proj, g)
    p = proj / "app.py"
    st = p.stat()
    data = fixture_sources["app.py"]
    forged = data.replace(b"helper(1)", b"helper(2)")  # same length
    assert len(forged) == len(data)
    p.write_bytes(forged)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))  # restore mtime_ns
    assert stale_files(proj, g) == ["app.py"]
    report = index_repo(proj, g)
    assert report.indexed == 1 and report.skipped == 3
    assert stale_files(proj, g) == []


def test_content_change_reindexes_and_updates_size(proj, store_path, fixture_sources):
    g = _open(store_path)
    index_repo(proj, g)
    new = fixture_sources["app.py"] + b"\ndef extra():\n    return 1\n"
    (proj / "app.py").write_bytes(new)
    report = index_repo(proj, g)
    assert report.indexed == 1 and report.skipped == 3
    assert rows(
        g, "MATCH (f:File {path: 'app.py'}) RETURN f.size, f.sha256"
    ) == [[len(new), hashlib.sha256(new).hexdigest()]]


def test_old_store_schema_migration(tmp_path, proj):
    """A pre-M1.4 store (File without size) is migrated by init_schema."""
    store = tmp_path / "old"
    g = open_graph(store)
    g.conn.execute(
        "CREATE NODE TABLE File(path STRING, lang STRING, sha256 STRING, "
        "mtime_ns INT64, indexed_at INT64, PRIMARY KEY(path))"
    )
    g.conn.execute(
        "CREATE (f:File {path: 'legacy.py', lang: 'python', sha256: 'x', "
        "mtime_ns: 1, indexed_at: 0})"
    )
    init_schema(g)  # must add size idempotently
    init_schema(g)
    assert rows(g, "MATCH (f:File {path: 'legacy.py'}) RETURN f.size") is not None
    report = index_repo(proj, g)  # non-empty (legacy File) ⇒ per-file path
    assert report.indexed == 4
    # legacy.py is absent from the walk ⇒ removed (m1.md §3.4), proj stored
    assert rows(g, "MATCH (f:File) RETURN count(f)")[0][0] == 4
    assert rows(g, "MATCH (f:File {path: 'legacy.py'}) RETURN count(f)")[0][0] == 0


# --- incremental on a bulk-produced store + impact map freshness ------------


def test_incremental_after_bulk(proj, store_path, fixture_sources):
    g = _open(store_path)
    index_repo(proj, g)  # bulk
    (proj / "pkg" / "core.py").write_bytes(
        fixture_sources["pkg/core.py"].replace(b"x + 1", b"x + 2")
    )
    report = index_repo(proj, g)
    assert report.indexed == 1
    # importer app.py refreshed: helper still resolves through the import
    assert rows(
        g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.file = 'app.py' "
        "RETURN s.file, s.name_path",
    ) == [["pkg/core.py", "helper"]]
    # I6: stored ranges match the live tree
    from m1.conftest import live_definitions

    stored = {}
    for np, sb, eb, bs, be in rows(
        g,
        "MATCH (s:Symbol) WHERE s.file = 'pkg/core.py' "
        "RETURN s.name_path, s.start_byte, s.end_byte, s.body_start, s.body_end",
    ):
        stored.setdefault(np, []).append((sb, eb, bs, be))
    assert {k: sorted(v) for k, v in stored.items()} == live_definitions(
        (proj / "pkg" / "core.py").read_bytes()
    )
    _resolution_invariants(g)


def test_impact_map_invalidated_on_writes(proj, store_path):
    g = _open(store_path)
    index_repo(proj, g)
    ro = Repo(graph=g, root=proj)
    before = impact(ro, "helper", 3)
    assert before  # helper has users
    remove_file(g, "pkg/core.py")
    assert impact(ro, "helper", 3) == []  # cache must not serve gone symbols
    assert where(ro, "helper") == []
    # re-add via replace_file: map rebuilds again
    src = (proj / "pkg" / "core.py").read_bytes()
    pack = get_pack("python")
    syms, refs, imports = pack.extract(pack.parse(src), src)
    replace_file(
        g, "pkg/core.py", "python", hashlib.sha256(src).hexdigest(),
        (proj / "pkg" / "core.py").stat().st_mtime_ns,
        syms, refs, imports, lambda f, r: resolve_ref(g, f, r),
    )
    assert where(ro, "helper") != []


# --- bulk MapResolver module->file memoization (issue #31) --------------------


class _CountingPack:
    """Fake pack whose map_module is pure over (file, module, the fixed File
    set) — the exact property the memo relies on — and counts its evaluations
    so the tests can assert memo behavior, not timing."""

    language_id = "counting"

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def map_module(self, file, module, exists):
        self.calls.append((file, module))
        return f"{module}.ex" if exists(f"{module}.ex") else None


def test_bulk_map_module_memoized_per_run(monkeypatch):
    """A cold run probes the same (file, module) pairs ~10x per ref (rule-2
    mapper + IMPORTS staging + the verify re-resolve); file_paths is frozen for
    the MapResolver's lifetime, so every pair must be computed ONCE — negative
    and refuse-to-guess results included (bug 35322e8)."""
    from zhao import resolve as resolve_mod
    from zhao.packs import _REGISTRY

    pack = _CountingPack()
    monkeypatch.setitem(_REGISTRY, "counting", pack)
    r = resolve_mod.MapResolver(
        {"a.ex": ("counting", "d1"), "b.ex": ("counting", "d2"),
         "Mod.ex": ("counting", "d3")},
        {},
        {},
    )
    assert r.map_module("a.ex", "Mod") == "Mod.ex"
    assert r.map_module("a.ex", "Mod") == "Mod.ex"
    assert pack.calls == [("a.ex", "Mod")]
    assert r.map_module("a.ex", "Gone") is None  # misses memoize too
    assert r.map_module("a.ex", "Gone") is None
    assert r.map_module("b.ex", "Mod") == "Mod.ex"  # a new key computes fresh
    assert pack.calls == [("a.ex", "Mod"), ("a.ex", "Gone"), ("b.ex", "Mod")]
    assert r.map_module("nope.ex", "Mod") is None  # unknown file: no probe
    assert len(pack.calls) == 3


def test_bulk_map_module_memo_is_per_instance(monkeypatch):
    """The memo lives on the resolver, never in module-global state: a new bulk
    run (a new MapResolver over a different File set) must answer from the
    CURRENT files, not a previous run's cached None (bug 35322e8)."""
    from zhao import resolve as resolve_mod
    from zhao.packs import _REGISTRY

    pack = _CountingPack()
    monkeypatch.setitem(_REGISTRY, "counting", pack)
    r1 = resolve_mod.MapResolver({"a.ex": ("counting", "d1")}, {}, {})
    assert r1.map_module("a.ex", "Ghost") is None
    r2 = resolve_mod.MapResolver(
        {"a.ex": ("counting", "d1"), "Ghost.ex": ("counting", "d2")}, {}, {}
    )
    assert r2.map_module("a.ex", "Ghost") == "Ghost.ex"


def test_bulk_map_module_memo_identical_to_uncached():
    """Behavioral equivalence on the REAL Elixir pack: the memoized bulk mapper
    returns exactly what the uncached pack probe returns for every candidate
    class — single hit, exactly-one refusal (two present), no hit, and an
    Erlang atom module that never maps (bug 35322e8)."""
    from zhao.resolve import MapResolver
    from zhao.packs import get_pack

    meta = {
        f: ("elixir", "d")
        for f in (
            "app.ex", "lib/app.ex", "lib/mirai_redux/app.ex",
            "helper.ex", "lib/helper.ex",
            "lib/mirai_redux/executive/context.ex",
        )
    }
    r = MapResolver(meta, {}, {})
    pack = get_pack("elixir")
    exists = lambda c: c in meta  # noqa: E731  mirrors MapResolver.file_paths
    for f in ("app.ex", "lib/app.ex", "lib/mirai_redux/app.ex"):
        for m in (
            "Helper",  # helper.ex AND lib/helper.ex present -> exactly-one None
            "MiraiRedux.Executive.Context",  # single present candidate
            "Nope.Missing",  # present nowhere
            ":gen_statem",  # erlang atom module never maps
        ):
            want = pack.map_module(f, m, exists)
            assert r.map_module(f, m) == want, (f, m)
            assert r.map_module(f, m) == want  # memo serves the same answer
