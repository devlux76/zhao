"""M3.3 cross-file transactions — ONE batch_id, per-file journal pre-images,
atomic per-file writes, ONE reindex, mid-batch rollback, undo{batch_id}
(docs/specs/m3-tests.md §3 rows 2, 6–7; m3.md §3.3/§4).

Red-first: glyphon.rename and glyphon.journal.undo_batch do not exist yet;
collection fails with ImportError until M3.3 lands. Preview/apply semantics
and collision: test_rename.py; uncertainty policy: test_rename_uncertainty.py
(split for the repository's <=500-line rule).

Pinned design (flagged in the tester report):
- undo_batch(j, repo, batch_id) -> UndoResult in glyphon.journal: restores
  ALL entries of the batch (reverse order), ONE reindex, pops the batch;
  any file changed since ⇒ stale_revision with ZERO restoration; unknown
  batch_id ⇒ unknown_target. revision=None on success (no single revision).
- Mid-batch write failure ⇒ applied=False, error_code="write_failed"
  (spec names no code; structured refusal per M2 convention), already-written
  files restored from their journal pre-images, batch entries removed.
- rename.py binds index_repo at module top level (m3.md §3.2 reindex
  observation convention) so the ONE-reindex spy works.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from glyphon.journal import open_journal, undo_batch
from glyphon.read import status, uses
from glyphon.rename import apply_rename
from glyphon.write import apply_text_edit, file_revision
from m2.conftest import (  # noqa: F401 (imported fixtures)
    build_indexed_repo,
    journal_dir,
    journal_entries,
)
from m3.rename_util import TX_SOURCES, disk_sources as _disk, expected_sources, journal_rows
from m3.write_ops_util import _oracle_ranges, _outline_ranges, _sha

ROOT = Path(__file__).resolve().parents[2]
RENAME_RUNNER = ROOT / "eval/rename/run.py"

TX_CALLERS = {("user_a.py", "use_a"), ("user_b.py", "use_b")}


# --- ONE batch_id / per-file journal / ONE reindex / atomic writes -----------


def test_one_batch_id_per_file_journal_one_reindex_atomic(
    build_indexed_repo, tmp_path, monkeypatch
):
    import glyphon.rename as rn
    import glyphon.write as w
    import glyphon.write_ops as wo

    repo = build_indexed_repo(TX_SOURCES)
    pre = _disk(repo, TX_SOURCES)
    # ONE reindex for the whole cross-file batch: spy every module that binds
    # the engine entry point (write/write_ops split convention, m3.md §3.2).
    calls = []
    real = rn.index_repo  # pinned: rename binds index_repo at top level

    def spy(root, graph, *a, **k):
        calls.append(1)
        return real(root, graph, *a, **k)

    monkeypatch.setattr(rn, "index_repo", spy)
    monkeypatch.setattr(w, "index_repo", spy)
    monkeypatch.setattr(wo, "index_repo", spy)
    # hard links keep the ORIGINAL inodes alive: an in-place write (or a
    # second write to the same file) would betray them (m2 convention).
    links = {}
    for f in TX_SOURCES:
        lnk = tmp_path / (f + ".lnk")
        os.link(repo.root / f, lnk)
        links[f] = lnk
    entries = sorted(p.name for p in repo.root.iterdir())

    res = apply_rename(repo, path="lib.py", name_path="add", new_name="triple")

    assert res.applied is True
    assert isinstance(res.batch_id, str) and res.batch_id
    assert len(calls) == 1  # ONE reindex for the whole batch
    for f, lnk in links.items():
        assert lnk.read_bytes() == pre[f]  # tmp+rename per file, never in place
    assert sorted(p.name for p in repo.root.iterdir()) == entries  # no tmp leftovers
    rows = journal_rows(tmp_path)
    assert len(rows) == len(TX_SOURCES)  # one pre-image PER affected file
    assert {r["batch_id"] for r in rows} == {res.batch_id}  # ONE batch_id
    assert {r["path"] for r in rows} == set(TX_SOURCES)
    expected = expected_sources(pre, res.sites, "add", "triple")
    assert _disk(repo, TX_SOURCES) == expected
    for r in rows:
        assert r["pre_revision"] == _sha(pre[r["path"]])
        assert r["post_revision"] == _sha(expected[r["path"]])
    for f in expected:
        assert _outline_ranges(repo, f) == _oracle_ranges(expected[f])
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "triple")} == TX_CALLERS
    assert uses(repo, "add") == []
    assert status(repo)["stale"] == []


# --- rollback on mid-batch failure (m3-tests §3 row 6) -----------------------


def test_rollback_mid_batch_failure(build_indexed_repo, tmp_path, monkeypatch):
    repo = build_indexed_repo(TX_SOURCES)
    pre = _disk(repo, TX_SOURCES)
    entries = sorted(p.name for p in repo.root.iterdir())
    links = {}
    for f in TX_SOURCES:
        lnk = tmp_path / (f + ".lnk")
        os.link(repo.root / f, lnk)
        links[f] = lnk
    # Deterministic mid-batch failure at the FILESYSTEM boundary: the second
    # distinct file an atomic write targets fails; the first already landed.
    # Order-agnostic: whichever file the implementation writes second fails.
    real_replace = os.replace
    targets = []

    def failing_replace(src, dst):
        d = os.fspath(dst)
        if d not in targets:
            targets.append(d)
        if len(targets) >= 2 and d == targets[1]:
            raise OSError("simulated mid-batch write failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)

    res = apply_rename(repo, path="lib.py", name_path="add", new_name="triple")

    assert res.applied is False
    assert res.error_code == "write_failed"  # structured, not an exception
    assert len(targets) >= 2  # the failure really fired mid-batch
    # ALL files back to pre-image bytes: no partial rename survives
    assert _disk(repo, TX_SOURCES) == pre
    for f, lnk in links.items():
        assert lnk.read_bytes() == pre[f]
    assert sorted(p.name for p in repo.root.iterdir()) == entries  # no tmp leftovers
    # graph consistent with the restored disk (resolution preservation)
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == TX_CALLERS
    assert uses(repo, "triple") == []
    for f in pre:
        assert _outline_ranges(repo, f) == _oracle_ranges(pre[f])
    assert status(repo)["stale"] == []
    # the rolled-back batch leaves NO journal entries behind
    assert journal_entries(tmp_path) == 0


# --- undo{batch_id} restores the WHOLE batch (m3-tests §3 row 7) -------------


def test_undo_batch_restores_all_files(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(TX_SOURCES)
    pre = _disk(repo, TX_SOURCES)
    res = apply_rename(repo, path="lib.py", name_path="add", new_name="triple")
    assert res.applied is True
    assert _disk(repo, TX_SOURCES) != pre
    assert journal_entries(tmp_path) == len(TX_SOURCES)

    j = open_journal(journal_dir(repo, tmp_path))
    undo = undo_batch(j, repo, res.batch_id)

    assert undo.ok is True
    assert undo.error_code is None
    assert _disk(repo, TX_SOURCES) == pre  # ALL files, atomically
    for f in pre:
        assert file_revision(repo, f) == _sha(pre[f])
        assert _outline_ranges(repo, f) == _oracle_ranges(pre[f])
    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "add")} == TX_CALLERS
    assert uses(repo, "triple") == []
    assert journal_entries(tmp_path) == 0  # whole batch popped
    assert status(repo)["stale"] == []


def test_undo_batch_unknown_id(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(TX_SOURCES)
    res = apply_rename(repo, path="lib.py", name_path="add", new_name="triple")
    assert res.applied is True
    post = _disk(repo, TX_SOURCES)

    j = open_journal(journal_dir(repo, tmp_path))
    undo = undo_batch(j, repo, "no-such-batch")

    assert undo.ok is False
    assert undo.error_code == "unknown_target"
    assert _disk(repo, TX_SOURCES) == post  # nothing touched
    assert journal_entries(tmp_path) == len(TX_SOURCES)


def test_undo_batch_stale_refuses_no_partial_restore(build_indexed_repo, tmp_path):
    repo = build_indexed_repo(TX_SOURCES)
    res = apply_rename(repo, path="lib.py", name_path="add", new_name="triple")
    assert res.applied is True
    post = _disk(repo, TX_SOURCES)
    late = post["user_a.py"] + b"# late edit\n"
    (repo.root / "user_a.py").write_bytes(late)  # changed since the batch

    j = open_journal(journal_dir(repo, tmp_path))
    undo = undo_batch(j, repo, res.batch_id)

    assert undo.ok is False
    assert undo.error_code == "stale_revision"
    # all-or-nothing gate: NO file of the batch is restored
    assert (repo.root / "lib.py").read_bytes() == post["lib.py"]
    assert (repo.root / "user_b.py").read_bytes() == post["user_b.py"]
    assert (repo.root / "user_a.py").read_bytes() == late
    assert journal_entries(tmp_path) == len(TX_SOURCES)


def test_undo_batch_leaves_other_batches(build_indexed_repo, tmp_path):
    sources = dict(TX_SOURCES) | {"solo.py": b"def solo():\n    return 0\n"}
    repo = build_indexed_repo(sources)
    pre = _disk(repo, sources)
    res = apply_rename(repo, path="lib.py", name_path="add", new_name="triple")
    assert res.applied is True
    solo = apply_text_edit(repo, path="solo.py", find="return 0", replace="return 1")
    assert solo.applied is True

    j = open_journal(journal_dir(repo, tmp_path))
    undo = undo_batch(j, repo, res.batch_id)

    assert undo.ok is True
    assert (repo.root / "lib.py").read_bytes() == pre["lib.py"]
    assert (repo.root / "user_a.py").read_bytes() == pre["user_a.py"]
    assert (repo.root / "user_b.py").read_bytes() == pre["user_b.py"]
    # the unrelated later batch survives untouched
    assert (repo.root / "solo.py").read_bytes() == b"def solo():\n    return 1\n"
    rows = journal_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["batch_id"] == solo.batch_id


# --- rename corpus gate (m3-tests §3 row 2; eval/rename/) --------------------


def test_rename_corpus_gate():
    proc = subprocess.run(
        [sys.executable, str(RENAME_RUNNER), "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    summary = json.loads(proc.stdout)

    assert summary["gate_pass"] is True
    results = summary["results"]
    assert len(results) >= 8  # corpus breadth floor
    for r in results:
        assert r["gate_pass"] is True, r
        assert r["missed_callers"] == 0  # every resolved caller updated
        assert r["false_edits"] == 0  # bytes outside renamed identifiers unchanged
        if r["mode"] == "uncertain":
            assert r["strict_refused"] is True
