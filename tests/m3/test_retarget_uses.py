"""bca96ab: incremental-refresh retargeting must REPLACE a ref's USES edge.

resolve.set_resolved MERGE'd the new edge without deleting the old one, so a
ref whose re-resolution moved to a different symbol kept USES edges to BOTH
targets. Repro (TS first-present mapping): with dep/index.ts indexed, adding
a higher-priority dep.ts moves './dep' from dep/index.ts to dep.ts — the
IMPORTS edge moves, but the call site's USES edge to dep/index.ts:g survived
and uses()/impact() of the OLD target still listed the ref.

Fix contract asserted here:
- re-resolution REPLACES the ref's USES edge (delete stale + create, in the
  caller's transaction) — both the skipped-importer path and the same-run
  written-file path;
- a ref that becomes unresolved loses its edge (Python exactly-one mapping:
  adding a pkg.py module file next to the pkg/__init__.py package makes the
  mapping ambiguous);
- a stale multi-edge ref (pre-fix store) is healed by the next refresh run;
- set_resolved is single-edge by contract when called directly;
- the warm graph always equals a cold index of the same final repo (shape
  identity, m1.4 §2.1) and no ref ever keeps two USES edges.
"""

import zhao.indexer as indexer

from zhao.graph import _rows, set_resolved
from zhao.indexer import index_repo
from zhao.read import Repo, activate_repo, impact, uses

from m1.conftest import _write_proj
from m3.conftest import assert_resolution_invariants, resolved_refs, uses_of

APP_TS = b"import { g } from './dep';\nexport function run() { return g(); }\n"
APP_TS_EDIT = b"import { g } from './dep';\nexport function run() { return g() + 1; }\n"
DEP_INDEX = b"export function g() { return 1; }\n"
DEP_TS = b"export function g() { return 2; }\n"

APP_PY = b"from pkg import thing\n\ndef run():\n    return thing()\n"
PKG_INIT = b"def thing():\n    return 1\n"
PKG_MOD = b"def thing():\n    return 2\n"


def ref_id(g, file: str, target_name: str) -> int:
    rows = _rows(
        g,
        "MATCH (r:Ref {file: $f, target_name: $t}) RETURN r.id",
        {"f": file, "t": target_name},
    )
    assert len(rows) == 1, f"expected exactly one ref {file}:{target_name}, got {rows}"
    return rows[0][0]


def symbol_id(g, file: str, name_path: str) -> int:
    rows = _rows(
        g,
        "MATCH (s:Symbol {file: $f, name_path: $n}) RETURN s.id",
        {"f": file, "n": name_path},
    )
    assert len(rows) == 1, f"expected exactly one symbol {file}:{name_path}, got {rows}"
    return rows[0][0]


def ref_edges(g, rid: int) -> list[tuple[str, str]]:
    """The ref's USES targets as (symbol.file, symbol.name_path), in id order."""
    return sorted(
        tuple(r)
        for r in _rows(
            g,
            "MATCH (r:Ref {id: $rid})-[:USES]->(s:Symbol) RETURN s.file, s.name_path",
            {"rid": rid},
        )
    )


def _repo_view(built) -> Repo:
    return Repo(graph=built.g, root=built.repo)


# --- the TypeScript retarget scenario (bug report repro) ---------------------


def test_initial_index_never_stacks_edges(build_indexed):
    """A cold index of the final repo has exactly one edge on the winner; the
    loser's public uses() is empty (the bug only ever appeared on refresh)."""
    built = build_indexed(
        {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX, "dep.ts": DEP_TS},
        name="rt-cold",
    )
    rid = ref_id(built.g, "main.ts", "g")
    assert ref_edges(built.g, rid) == [("dep.ts", "g")]
    view = _repo_view(built)
    assert [h["file"] for h in uses(view, "g", file="dep.ts")] == ["main.ts"]
    assert uses(view, "g", file="dep/index.ts") == []
    assert_resolution_invariants(built.g)


def test_ts_retarget_replaces_uses_edge(build_indexed):
    """Skipped importer: adding higher-priority dep.ts must MOVE the USES edge."""
    inc = build_indexed(
        {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX}, name="rt-skip"
    )
    rid = ref_id(inc.g, "main.ts", "g")
    assert ref_edges(inc.g, rid) == [("dep/index.ts", "g")]  # pre-state, one edge

    (inc.repo / "dep.ts").write_bytes(DEP_TS)
    index_repo(inc.repo, inc.g)

    # Exactly ONE USES edge, on the NEW target; the old edge is gone.
    assert ref_edges(inc.g, rid) == [("dep.ts", "g")]
    assert _rows(
        inc.g,
        "MATCH (f:File {path: 'main.ts'})-[:IMPORTS]->(b:File) RETURN b.path",
    ) == [["dep.ts"]]  # (the IMPORTS diff already moved correctly)

    old_sid = symbol_id(inc.g, "dep/index.ts", "g")
    # uses()/impact() of the OLD target must no longer list the ref.
    assert uses(_repo_view(inc), "g", file="dep/index.ts") == []
    assert _rows(
        inc.g,
        "MATCH (r:Ref)-[:USES]->(s:Symbol {id: $id}) RETURN r.id",
        {"id": old_sid},
    ) == []
    assert uses_of(inc.g, "g") == [("main.ts", "run")]
    new_view = _repo_view(inc)
    assert [h["file"] for h in uses(new_view, "g", file="dep.ts")] == ["main.ts"]

    cold = build_indexed(
        {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX, "dep.ts": DEP_TS},
        name="rt-skip-cold",
    )
    assert resolved_refs(inc.g) == resolved_refs(cold.g)
    assert impact(new_view, "g", 2) == impact(_repo_view(cold), "g", 2)
    assert_resolution_invariants(inc.g)


def test_ts_retarget_same_run_importer_edit(build_indexed):
    """Written importer: replace_file CREATEs the write-time edge, the deferred
    refresh flip to the new target must drop it, not stack a second edge.

    app.ts sorts BEFORE dep.ts, so at write time only dep/index.ts is in the
    File set (edge A); dep.ts's write then retargets './dep' (edge B)."""
    inc = build_indexed(
        {"app.ts": APP_TS, "dep/index.ts": DEP_INDEX}, name="rt-write"
    )
    (inc.repo / "dep.ts").write_bytes(DEP_TS)
    (inc.repo / "app.ts").write_bytes(APP_TS_EDIT)  # edited in the SAME run
    index_repo(inc.repo, inc.g)

    rid = ref_id(inc.g, "app.ts", "g")
    assert ref_edges(inc.g, rid) == [("dep.ts", "g")]
    assert uses(_repo_view(inc), "g", file="dep/index.ts") == []
    cold = build_indexed(
        {"app.ts": APP_TS_EDIT, "dep/index.ts": DEP_INDEX, "dep.ts": DEP_TS},
        name="rt-write-cold",
    )
    assert resolved_refs(inc.g) == resolved_refs(cold.g)
    assert_resolution_invariants(inc.g)


def test_warm_retry_is_idempotent(build_indexed, monkeypatch):
    """A second index run with no source change must skip everything, keep the
    single NEW edge, and leave the old target's public uses() empty. A stamped
    fresh store must not run the legacy duplicate scan or rewrite a ref."""
    inc = build_indexed(
        {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX}, name="rt-idem"
    )
    (inc.repo / "dep.ts").write_bytes(DEP_TS)
    index_repo(inc.repo, inc.g)
    rid = ref_id(inc.g, "main.ts", "g")
    assert ref_edges(inc.g, rid) == [("dep.ts", "g")]

    scans: list[int] = []
    refreshes: list[int] = []
    orig_scan = indexer._duplicate_uses_files
    orig_refresh = indexer.refresh_resolution
    monkeypatch.setattr(
        indexer,
        "_duplicate_uses_files",
        lambda g: scans.append(1) or orig_scan(g),
    )
    monkeypatch.setattr(
        indexer,
        "refresh_resolution",
        lambda *a, **k: refreshes.append(1) or orig_refresh(*a, **k),
    )
    report = index_repo(inc.repo, inc.g)  # pure warm retry
    assert (report.indexed, report.removed) == (0, 0)
    assert scans == []  # cold bulk stamped this store
    assert refreshes == []  # no ref rewrite
    assert ref_edges(inc.g, rid) == [("dep.ts", "g")]
    view = _repo_view(inc)
    assert [h["file"] for h in uses(view, "g", file="dep.ts")] == ["main.ts"]
    assert uses(view, "g", file="dep/index.ts") == []
    assert_resolution_invariants(inc.g)


def test_reverse_retarget_restores_original_edge(build_indexed):
    """Deleting dep.ts moves './dep' back to dep/index.ts with exactly ONE
    edge; the removed target no longer receives a use."""
    inc = build_indexed(
        {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX}, name="rt-reverse"
    )
    (inc.repo / "dep.ts").write_bytes(DEP_TS)
    index_repo(inc.repo, inc.g)
    rid = ref_id(inc.g, "main.ts", "g")
    assert ref_edges(inc.g, rid) == [("dep.ts", "g")]

    (inc.repo / "dep.ts").unlink()
    index_repo(inc.repo, inc.g)

    assert ref_edges(inc.g, rid) == [("dep/index.ts", "g")]
    view = _repo_view(inc)
    assert [h["file"] for h in uses(view, "g", file="dep/index.ts")] == ["main.ts"]
    assert uses(view, "g", file="dep.ts") == []
    assert_resolution_invariants(inc.g)


# --- the Python equivalent: module file shadows a package __init__ ----------


def test_python_module_shadow_of_package_init_drops_uses_edge(build_indexed):
    """Adding pkg.py next to pkg/__init__.py: exactly-one mapping refuses
    (both candidates present) ⇒ the ref becomes unresolved and must LOSE its
    USES edge; uses()/impact() of the old target no longer list it."""
    inc = build_indexed(
        {"app.py": APP_PY, "pkg/__init__.py": PKG_INIT}, name="rt-py"
    )
    rid = ref_id(inc.g, "app.py", "thing")
    assert ref_edges(inc.g, rid) == [("pkg/__init__.py", "thing")]

    (inc.repo / "pkg.py").write_bytes(PKG_MOD)
    index_repo(inc.repo, inc.g)

    assert ref_edges(inc.g, rid) == []  # unresolved: zero USES edges
    assert _rows(
        inc.g, "MATCH (r:Ref {id: $rid}) RETURN r.resolved", {"rid": rid}
    ) == [[False]]
    view = _repo_view(inc)
    assert uses(view, "thing", file="pkg/__init__.py") == []
    assert uses_of(inc.g, "thing") == []
    assert impact(view, "thing", 1) == []

    cold = build_indexed(
        {"app.py": APP_PY, "pkg/__init__.py": PKG_INIT, "pkg.py": PKG_MOD},
        name="rt-py-cold",
    )
    assert resolved_refs(inc.g) == resolved_refs(cold.g)
    assert_resolution_invariants(inc.g)


# --- set_resolved contract + stale-store healing -----------------------------


def test_set_resolved_replaces_existing_edge(build_indexed):
    """Direct contract: every non-None set_resolved leaves EXACTLY ONE USES
    edge on the ref (the given target); None drops the edge entirely."""
    built = build_indexed(
        {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX, "dep.ts": DEP_TS},
        name="rt-unit",
    )
    g = built.g
    rid = ref_id(g, "main.ts", "g")
    old_sid = symbol_id(g, "dep/index.ts", "g")
    new_sid = symbol_id(g, "dep.ts", "g")
    assert ref_edges(g, rid) == [("dep.ts", "g")]  # cold: unique first-present

    set_resolved(g, rid, old_sid)
    assert ref_edges(g, rid) == [("dep/index.ts", "g")]

    set_resolved(g, rid, new_sid)  # idempotent retarget back
    assert ref_edges(g, rid) == [("dep.ts", "g")]

    set_resolved(g, rid, None)
    assert ref_edges(g, rid) == []
    assert _rows(g, "MATCH (r:Ref {id: $rid}) RETURN r.resolved", {"rid": rid}) == [
        [False]
    ]


def test_stale_double_edge_healed_by_noop_reindex(build_indexed):
    """Pre-fix stores hold double edges; a NO-CHANGE index run must heal them,
    even though the seeded current answer matches the re-resolved target (the
    pure no-op case must still strip the stale edge, with no synthetic edit)."""
    built = build_indexed(
        {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX, "dep.ts": DEP_TS},
        name="rt-heal",
    )
    g = built.g
    rid = ref_id(g, "main.ts", "g")
    old_sid = symbol_id(g, "dep/index.ts", "g")
    g.conn.execute(
        "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) CREATE (r)-[:USES]->(s)",
        {"rid": rid, "sid": old_sid},
    )  # simulate the obsolete MERGE-left edge of the pre-fix bug
    g.conn.execute(
        "MATCH (m:Meta {k: 'uses_single_edge'}) DELETE m"
    )  # ... and the pre-fix store predates the one-time repair marker
    assert ref_edges(g, rid) == [("dep.ts", "g"), ("dep/index.ts", "g")]

    report = index_repo(built.repo, g)  # NO source edit
    assert (report.indexed, report.removed) == (0, 0)
    assert _rows(g, "MATCH (m:Meta {k: 'uses_single_edge'}) RETURN m.v") == [["1"]]

    assert ref_edges(g, rid) == [("dep.ts", "g")]  # stale edge removed, target kept
    view = _repo_view(built)
    assert uses(view, "g", file="dep/index.ts") == []
    assert [h["file"] for h in uses(view, "g", file="dep.ts")] == ["main.ts"]
    assert_resolution_invariants(g)

    index_repo(built.repo, g)  # healed store stays healed
    assert ref_edges(g, rid) == [("dep.ts", "g")]
    assert_resolution_invariants(g)


def test_legacy_double_edge_heals_on_reactivation(tmp_path, monkeypatch):
    """A persisted pre-fix store is repaired by the normal activate+index
    sequence (mcp_session.activate): close it with the stale second edge and
    NO repair marker, reopen the same state dir, and run index_repo with NO
    source edits. The first run scans once and stamps; the next stays
    scan-free and rewrite-free."""
    root = tmp_path / "rt-legacy"
    _write_proj(root, {"main.ts": APP_TS, "dep/index.ts": DEP_INDEX})
    state = tmp_path / "rt-legacy-state"
    repo = activate_repo(root, state_dir=state)
    index_repo(root, repo.graph)

    (root / "dep.ts").write_bytes(DEP_TS)
    index_repo(root, repo.graph)
    g = repo.graph
    rid = ref_id(g, "main.ts", "g")
    assert ref_edges(g, rid) == [("dep.ts", "g")]
    old_sid = symbol_id(g, "dep/index.ts", "g")
    g.conn.execute(
        "MATCH (r:Ref {id: $rid}), (s:Symbol {id: $sid}) CREATE (r)-[:USES]->(s)",
        {"rid": rid, "sid": old_sid},
    )  # the pre-fix store's extra edge
    g.conn.execute(
        "MATCH (m:Meta {k: 'uses_single_edge'}) DELETE m"
    )  # ... written before the one-time repair marker existed
    assert ref_edges(g, rid) == [("dep.ts", "g"), ("dep/index.ts", "g")]
    g.conn.close()
    g.db.close()

    scans: list[int] = []
    refreshes: list[int] = []
    orig_scan = indexer._duplicate_uses_files
    orig_refresh = indexer.refresh_resolution
    monkeypatch.setattr(
        indexer,
        "_duplicate_uses_files",
        lambda graph: scans.append(1) or orig_scan(graph),
    )
    monkeypatch.setattr(
        indexer,
        "refresh_resolution",
        lambda *a, **k: refreshes.append(1) or orig_refresh(*a, **k),
    )

    reopened = activate_repo(root, state_dir=state)  # normal activation
    report = index_repo(root, reopened.graph)  # normal reindex, no source edit
    assert (report.indexed, report.removed) == (0, 0)
    assert scans == [1]  # the one-time legacy probe ran
    assert refreshes  # ... and repaired the affected file
    first_refreshes = len(refreshes)

    assert ref_edges(reopened.graph, rid) == [("dep.ts", "g")]
    view = Repo(reopened.graph, root)
    assert uses(view, "g", file="dep/index.ts") == []
    assert [h["file"] for h in uses(view, "g", file="dep.ts")] == ["main.ts"]
    assert_resolution_invariants(reopened.graph)
    assert _rows(
        reopened.graph, "MATCH (m:Meta {k: 'uses_single_edge'}) RETURN m.v"
    ) == [["1"]]

    report = index_repo(root, reopened.graph)  # already stamped, no change
    assert (report.indexed, report.removed) == (0, 0)
    assert scans == [1]  # no broad USES scan on the next warm no-op
    assert len(refreshes) == first_refreshes  # and no ref rewrite
    assert ref_edges(reopened.graph, rid) == [("dep.ts", "g")]
