"""71cadd9 / #44: heal stored TypeScript USES written by the old analysis key.

Before e1006b0 the (bindings, imports) analysis cache was keyed by
(lang, digest), so byte-identical dep.ts/dep.tsx shared ONE analysis. A stored
main.ts ref could then be left unresolved (or resolved against the wrong
symbol). The suffix-keyed key fixed fresh indexes; these tests pin the
one-time repair of an ALREADY PERSISTED store on the normal activate+reindex
path, with no source edits.

The fixture is a faithful pre-fix store built through the real cold path with
the legacy key monkeypatched in, then stripped of the repair marker (which the
current code stamps on every cold index). Non-TS files are present to prove
the repair never touches another pack.
"""

import pytest

from zhao import bulk, indexer, resolve, resolve_analysis
from zhao.graph import _rows, init_schema
from zhao.indexer import index_repo
from zhao.read import Repo, activate_repo, uses

from m1.conftest import _write_proj
from m3.conftest import assert_resolution_invariants
from m3.test_reindex_cache_consistency import _FailingConn, _Injected

TS_DEP = b"const x = <T>(y);\nexport function g() { return h(); }\nfunction h() { return 1; }\n"
TS_MAIN = b"import { g } from './dep';\nexport function run() { return g(); }\n"
KEEP_PY = b"def ping():\n    return 1\n\ndef caller():\n    return ping()\n"
KEEP_GO = b"package keep\n\nfunc Ping() int { return 1 }\n\nfunc Caller() int { return Ping() }\n"
KEEP_EX = b"defmodule K do\n  def ping, do: 1\n  def caller, do: ping()\nend\n"

SOURCES = {
    "dep.ts": TS_DEP,
    "dep.tsx": TS_DEP,
    "main.ts": TS_MAIN,
    "keep.py": KEEP_PY,
    "keep.go": KEEP_GO,
    "keep.ex": KEEP_EX,
}
NON_TS = ("keep.ex", "keep.go", "keep.py")


def _legacy_key(lang: str, file: str, digest: str) -> tuple[str, str]:
    """The pre-e1006b0 key: the grammar suffix is lost."""
    return (lang, digest)


def _close(g) -> None:
    g.conn.close()
    g.db.close()


def _marker(g) -> list[list]:
    return _rows(
        g,
        "MATCH (m:Meta {k: $k}) RETURN m.v",
        {"k": indexer._TS_ANALYSIS_MARKER},
    )


def _ref_id(g, file: str, target_name: str) -> int:
    rows = _rows(
        g,
        "MATCH (r:Ref {file: $f, target_name: $t}) RETURN r.id",
        {"f": file, "t": target_name},
    )
    assert len(rows) == 1, f"expected one ref {file}:{target_name}, got {rows}"
    return rows[0][0]


def _ref_edges(g, rid: int) -> list[tuple[str, str]]:
    return sorted(
        tuple(r)
        for r in _rows(
            g,
            "MATCH (r:Ref {id: $rid})-[:USES]->(s:Symbol) RETURN s.file, s.name_path",
            {"rid": rid},
        )
    )


def _legacy_store(tmp_path, monkeypatch, name: str):
    """Persist a store the old analysis key would have written."""
    root = tmp_path / name
    _write_proj(root, SOURCES)
    state = tmp_path / f"{name}-state"
    with monkeypatch.context() as m:
        m.setattr(bulk, "analysis_key", _legacy_key)
        m.setattr(resolve, "analysis_key", _legacy_key)
        repo = activate_repo(root, state_dir=state)
        index_repo(root, repo.graph)
    # The pre-fix store predates the marker; cold indexing under the CURRENT
    # engine still writes it, so drop it to reproduce the persisted shape.
    repo.graph.conn.execute(
        "MATCH (m:Meta {k: $k}) DELETE m",
        {"k": indexer._TS_ANALYSIS_MARKER},
    )
    resolve_analysis._ANALYSIS_CACHE.clear()
    return repo, root, state


def _assert_legacy_shape(g) -> None:
    rid = _ref_id(g, "main.ts", "g")
    assert _ref_edges(g, rid) == []
    assert _rows(g, "MATCH (r:Ref {id: $rid}) RETURN r.resolved", {"rid": rid}) == [
        [False]
    ]
    # The IMPORTS edge already selects dep.ts; only the analysis was wrong.
    assert _rows(
        g,
        "MATCH (f:File {path: 'main.ts'})-[:IMPORTS]->(b:File) RETURN b.path",
    ) == [["dep.ts"]]


def _assert_healed(g, root) -> None:
    rid = _ref_id(g, "main.ts", "g")
    assert _ref_edges(g, rid) == [("dep.ts", "g")]
    view = Repo(g, root)
    assert [h["file"] for h in uses(view, "g", file="dep.ts")] == ["main.ts"]
    assert uses(view, "g", file="dep.tsx") == []  # no phantom .tsx edge
    assert_resolution_invariants(g)


def _non_ts_snapshot(g) -> dict:
    ps = sorted(NON_TS)
    params = {"ps": ps}
    return {
        "files": _rows(
            g,
            "MATCH (f:File) WHERE f.path IN $ps RETURN f.path, f.lang, f.sha256, "
            "f.mtime_ns, f.size, f.indexed_at ORDER BY f.path",
            params,
        ),
        "symbols": _rows(
            g,
            "MATCH (s:Symbol) WHERE s.file IN $ps RETURN s.id, s.file, s.name_path, "
            "s.kind, s.start_byte, s.end_byte, s.sig_hash ORDER BY s.id",
            params,
        ),
        "refs": _rows(
            g,
            "MATCH (r:Ref) WHERE r.file IN $ps RETURN r.id, r.file, r.target_name, "
            "r.kind, r.start_byte, r.end_byte, r.resolved ORDER BY r.id",
            params,
        ),
        "uses": _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE r.file IN $ps AND s.file IN $ps "
            "RETURN r.id, s.id ORDER BY r.id, s.id",
            params,
        ),
        "imports": _rows(
            g,
            "MATCH (a:File)-[:IMPORTS]->(b:File) WHERE a.path IN $ps AND b.path IN $ps "
            "RETURN a.path, b.path ORDER BY a.path, b.path",
            params,
        ),
    }


def test_no_edits_reopen_heals_legacy_ts_uses(tmp_path, monkeypatch):
    """Normal activation + reindex, zero source edits: the ref gains the
    correct dep.ts edge and stays off dep.tsx."""
    repo, root, state = _legacy_store(tmp_path, monkeypatch, "ts-legacy-reopen")
    _assert_legacy_shape(repo.graph)
    _close(repo.graph)

    reopened = activate_repo(root, state_dir=state)
    report = index_repo(root, reopened.graph)

    assert (report.indexed, report.removed) == (0, 0)
    _assert_healed(reopened.graph, root)
    assert _marker(reopened.graph) == [[indexer._TS_ANALYSIS_VERSION]]


def test_heal_survives_another_reopen(tmp_path, monkeypatch):
    """The repair is stored, not process memory: close, reopen, and reindex
    again with no edits keeps the corrected edge and the single marker."""
    repo, root, state = _legacy_store(tmp_path, monkeypatch, "ts-legacy-persist")
    _close(repo.graph)
    healed = activate_repo(root, state_dir=state)
    index_repo(root, healed.graph)
    _assert_healed(healed.graph, root)
    _close(healed.graph)

    resolve_analysis._ANALYSIS_CACHE.clear()
    reopened = activate_repo(root, state_dir=state)
    report = index_repo(root, reopened.graph)

    assert (report.indexed, report.removed) == (0, 0)
    _assert_healed(reopened.graph, root)
    assert _rows(
        reopened.graph,
        "MATCH (m:Meta {k: $k}) RETURN count(m)",
        {"k": indexer._TS_ANALYSIS_MARKER},
    ) == [[1]]


def test_legacy_heal_leaves_non_ts_graph_untouched(tmp_path, monkeypatch):
    """Only TypeScript refs are re-resolved; every other pack's rows and
    edges are byte-identical after the repair."""
    repo, root, state = _legacy_store(tmp_path, monkeypatch, "ts-legacy-other")
    before = _non_ts_snapshot(repo.graph)
    _close(repo.graph)

    reopened = activate_repo(root, state_dir=state)
    report = index_repo(root, reopened.graph)

    assert report.indexed == 0
    assert _non_ts_snapshot(reopened.graph) == before
    _assert_healed(reopened.graph, root)


def test_failed_legacy_heal_leaves_marker_unset_and_retries(tmp_path, monkeypatch):
    """A refresh failure must not stamp: the next run retries and heals."""
    repo, root, _state = _legacy_store(tmp_path, monkeypatch, "ts-legacy-retry")
    g = repo.graph
    rid = _ref_id(g, "main.ts", "g")
    proxy = _FailingConn(g.conn)
    proxy.needle = "SET r.resolved = true"
    g.conn = proxy
    try:
        with pytest.raises(_Injected):
            index_repo(root, g)
        assert _marker(g) == []
        assert _ref_edges(g, rid) == []  # still the persisted pre-fix state
    finally:
        proxy.needle = None
        g.conn = proxy._inner

    report = index_repo(root, g)

    assert report.indexed == 0
    _assert_healed(g, root)
    assert _marker(g) == [[indexer._TS_ANALYSIS_VERSION]]


def test_stamped_warm_noop_skips_legacy_scan(tmp_path, monkeypatch):
    """After the stamp, a warm no-op pays one point lookup: no legacy Ref
    scan and no refresh, twice in a row."""
    repo, root, state = _legacy_store(tmp_path, monkeypatch, "ts-legacy-warm")
    _close(repo.graph)
    reopened = activate_repo(root, state_dir=state)
    index_repo(root, reopened.graph)
    g = reopened.graph

    scans: list[int] = []
    refreshes: list[str] = []
    orig_scan = indexer._ts_legacy_files
    orig_refresh = indexer.refresh_resolution
    monkeypatch.setattr(
        indexer,
        "_ts_legacy_files",
        lambda gr, stored: scans.append(1) or orig_scan(gr, stored),
    )
    monkeypatch.setattr(
        indexer,
        "refresh_resolution",
        lambda *a, **k: refreshes.append(a[1]) or orig_refresh(*a, **k),
    )

    for _ in range(2):
        report = index_repo(root, g)
        assert (report.indexed, report.removed) == (0, 0)

    assert scans == []
    assert refreshes == []
    _assert_healed(g, root)
    assert _rows(
        g,
        "MATCH (m:Meta {k: $k}) RETURN count(m)",
        {"k": indexer._TS_ANALYSIS_MARKER},
    ) == [[1]]


def test_cold_index_stamps_marker_and_schema_does_not_duplicate(build_indexed):
    """Fresh stores cannot hold pre-fix edges, so they are stamped directly;
    a later schema open does not add a second marker."""
    built = build_indexed(
        {"dep.ts": TS_DEP, "dep.tsx": TS_DEP, "main.ts": TS_MAIN},
        name="ts-fresh-stamp",
    )
    g = built.g
    assert _marker(g) == [[indexer._TS_ANALYSIS_VERSION]]
    _assert_healed(g, built.repo)

    init_schema(g)
    assert _rows(
        g,
        "MATCH (m:Meta {k: $k}) RETURN count(m)",
        {"k": indexer._TS_ANALYSIS_MARKER},
    ) == [[1]]