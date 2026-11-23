"""Regressions for three write-path hardening defects (independent review #1–3).

Hermetic: reuses the M2 ``repo`` / ``build_indexed_repo`` fixtures; every repo
and Ladybug store lives under pytest's ``tmp_path``; one Ladybug handle per
store. No sleeps, threads, network or services: all faults are monkeypatch
sentinels (see injection points below).

Injection points (deliberately chosen so they land in the intended window):

* D1 race: ``glyphon.write.preview_replace_body`` is wrapped; the external
  write happens AFTER the real preview has read its source and BEFORE apply
  resumes. No implementation detail of apply's commit sequence is assumed.
* D2a crash-before-write: ``atomic_write`` is replaced by a raiser in both
  ``glyphon.write`` and ``glyphon.journal`` (both import it by name); record
  has already committed when it fires.
* D2b crash-before-reindex: ``index_repo`` is replaced by a raiser in both
  ``glyphon.write`` and ``glyphon.write_ops``; the wrapper asserts the new
  bytes are already on disk when it fires.

Flagged design choices (simplest resolutions; no spec pins them yet):

* Recovery API: ``glyphon.journal.recover(repo)``, explicit and idempotent;
  the tests deliberately use ``getattr`` so an absent API is a behavioral
  AssertionError (RED), never a collection/ImportError. Tests assert on
  observable state (disk / journal rows / graph), not a result-field shape.
* Crash-before-write entry: DELETE the unmatched undo entry (its pre-image is
  the bytes still on disk, so there is nothing to undo). A quarantine table
  would satisfy the same "undo not obstructed" contract but would change the
  row-count assertions here.
* Crash-after-write entry: KEEP the valid undo entry and reindex the graph.
* Preview binding: apply must compare the disk revision against the source
  revision of its own preview immediately before committing; the tests do
  not require a particular field name on SpliceResult.
* Permission policy: copy the target's original mode bits through both apply
  and undo (tmp+rename alone must not downgrade to mkstemp's 0600).
"""

import hashlib
import sqlite3
from pathlib import Path

import pytest

import glyphon.journal as journal_mod
import glyphon.write as write_mod
from glyphon.journal import open_journal, peek_last, undo_last
from glyphon.read import outline, status
from glyphon.write import apply_replace_body, preview_replace_body
from m1.conftest import live_definitions, state_dir  # noqa: F401 (fixture)
from m2.conftest import (  # noqa: F401 (imported fixtures)
    build_indexed_repo,
    journal_dir,
    journal_entries,
    repo,
    write_proj,
)

NEW_CODE = "return a - b - 1"
SCRIPT_V1 = b"def run():\n    return 1\n"


class _Crash(RuntimeError):
    """Sentinel fault injected at a transaction boundary."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ranges(r, path: str) -> dict:
    return {
        s["name_path"]: (s["start_byte"], s["end_byte"], s["body_start"], s["body_end"])
        for s in outline(r, path)
    }


def _oracle(source: bytes) -> dict:
    return {name: ranges[0] for name, ranges in live_definitions(source).items()}


def _journal_rows(state_dir: Path) -> list:
    """Raw journal rows, schema-agnostic (fresh read-only handle each call)."""
    rows: list = []
    for db in sorted(Path(state_dir).rglob("journal.db")):
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            tables = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for table in tables:
                rows.extend(con.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall())
        finally:
            con.close()
    return rows


def _snapshot(r, state_dir: Path) -> dict:
    return {
        "bytes": (r.root / "arith.py").read_bytes(),
        "journal": _journal_rows(state_dir),
        "ranges": _ranges(r, "arith.py"),
        "status": status(r),
    }


def _recover(r):
    """Resolve the proposed recovery entry point; absent ⇒ behavioral RED."""
    fn = getattr(journal_mod, "recover", None)
    assert callable(fn), "glyphon.journal.recover(repo) is not implemented"
    return fn(r)


def _crash_raiser(monkeypatch, targets) -> list:
    calls: list = []

    def crash(*args, **kwargs):
        calls.append(1)
        raise _Crash("injected transaction crash")

    for module, name in targets:
        monkeypatch.setattr(module, name, crash, raising=False)
    return calls


def _crash_after_write(r, monkeypatch, code: str = NEW_CODE) -> tuple[bytes, object]:
    """Crash at reindex, AFTER atomic_write landed; return (pre_image, preview)."""
    target = r.root / "arith.py"
    pre = target.read_bytes()
    preview = preview_replace_body(r, "arith.py", "add", code)
    assert preview.ok is True

    calls: list = []

    def crash(root, graph, *args, **kwargs):
        # Write-landed proof: this assertion runs inside the injected hook.
        assert target.read_bytes() == preview.new_source
        calls.append(1)
        raise _Crash("injected crash after write, before reindex")

    with monkeypatch.context() as mp:
        mp.setattr(write_mod, "index_repo", crash, raising=False)
        import glyphon.write_ops as write_ops

        if hasattr(write_ops, "index_repo"):
            mp.setattr(write_ops, "index_repo", crash)
        with pytest.raises(_Crash):
            apply_replace_body(r, "arith.py", "add", code)
    assert calls  # the injection point was actually reached
    return pre, preview


# --- D1: preview -> apply race ------------------------------------------------


def test_apply_refuses_external_edit_between_preview_and_commit(
    repo, state_dir, monkeypatch
):
    target = repo.root / "arith.py"
    pre = target.read_bytes()
    external = pre + b"\n# external edit\n"
    hook_calls: list = []
    real_preview = write_mod.preview_replace_body

    def preview_then_external(*args, **kwargs):
        result = real_preview(*args, **kwargs)
        assert result.ok is True
        assert target.read_bytes() == pre  # preview itself never mutates
        target.write_bytes(external)  # external actor, IN the race window
        hook_calls.append(1)
        return result

    monkeypatch.setattr(write_mod, "preview_replace_body", preview_then_external)

    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE)

    assert hook_calls  # injection landed after the preview read
    assert res.applied is False
    assert res.error_code == "stale_revision"
    assert target.read_bytes() == external  # external bytes preserved
    assert journal_entries(state_dir) == 0  # ZERO mutation


def test_apply_clean_control_without_external_edit(repo, state_dir, monkeypatch):
    target = repo.root / "arith.py"
    hook_calls: list = []
    real_preview = write_mod.preview_replace_body
    expected = real_preview(repo, "arith.py", "add", NEW_CODE)
    assert expected.ok is True

    def spy_preview(*args, **kwargs):
        hook_calls.append(1)
        return real_preview(*args, **kwargs)

    monkeypatch.setattr(write_mod, "preview_replace_body", spy_preview)

    res = apply_replace_body(repo, "arith.py", "add", NEW_CODE)

    assert hook_calls  # same hook, no external write
    assert res.applied is True
    assert target.read_bytes() == expected.new_source
    assert res.new_revision == _sha(expected.new_source)
    assert journal_entries(state_dir) == 1


# --- D2: transaction recovery -------------------------------------------------


def test_recovery_clears_entry_when_write_never_landed(
    repo, state_dir, monkeypatch
):
    target = repo.root / "arith.py"
    pre = target.read_bytes()

    with monkeypatch.context() as mp:
        calls = _crash_raiser(
            mp, [(write_mod, "atomic_write"), (journal_mod, "atomic_write")]
        )
        with pytest.raises(_Crash):
            apply_replace_body(repo, "arith.py", "add", NEW_CODE)
    assert calls  # journal.record committed, then the write crashed
    assert target.read_bytes() == pre
    assert journal_entries(state_dir) == 1
    assert status(repo)["stale"] == []  # graph still matches the surviving bytes

    _recover(repo)

    assert journal_entries(state_dir) == 0  # unmatched entry cleared
    j = _journal(repo, state_dir)
    assert peek_last(j, repo, "arith.py").error_code == "unknown_target"
    assert target.read_bytes() == pre
    j.conn.close()

    # undo still works on a subsequent ordinary write
    assert apply_replace_body(repo, "arith.py", "add", NEW_CODE).applied is True
    j2 = _journal(repo, state_dir)
    assert undo_last(j2, repo, "arith.py").ok is True
    assert target.read_bytes() == pre


def _journal(repo, state_dir: Path):
    return open_journal(journal_dir(repo, state_dir))


def test_recovery_reindexes_when_write_landed_before_reindex(
    repo, state_dir, monkeypatch
):
    pre, preview = _crash_after_write(repo, monkeypatch)
    target = repo.root / "arith.py"
    assert target.read_bytes() == preview.new_source
    assert journal_entries(state_dir) == 1
    assert "arith.py" in status(repo)["stale"]  # graph never silently current

    _recover(repo)

    assert status(repo)["stale"] == []
    assert _ranges(repo, "arith.py") == _oracle(preview.new_source)
    assert target.read_bytes() == preview.new_source
    assert journal_entries(state_dir) == 1  # valid undo history kept

    j = _journal(repo, state_dir)
    assert undo_last(j, repo, "arith.py").ok is True
    assert target.read_bytes() == pre
    assert status(repo)["stale"] == []


def test_recovery_is_idempotent(repo, state_dir, monkeypatch):
    _crash_after_write(repo, monkeypatch)
    _recover(repo)
    before = _snapshot(repo, state_dir)

    _recover(repo)

    assert _snapshot(repo, state_dir) == before


def test_recovery_clean_repo_is_noop(repo, state_dir):
    before = _snapshot(repo, state_dir)

    _recover(repo)

    assert _snapshot(repo, state_dir) == before


# --- D3: permission preservation through apply and undo -----------------------


@pytest.mark.parametrize("mode", [0o755, 0o640])
def test_apply_and_undo_preserve_file_mode(build_indexed_repo, tmp_path, mode):
    r = build_indexed_repo({"script.py": SCRIPT_V1})
    target = r.root / "script.py"
    target.chmod(mode)
    assert target.stat().st_mode & 0o777 == mode  # arrange guard

    applied = apply_replace_body(r, "script.py", "run", "return 2")

    assert applied.applied is True
    assert target.stat().st_mode & 0o777 == mode

    j = _journal(r, tmp_path)
    assert undo_last(j, r, "script.py").ok is True
    assert target.stat().st_mode & 0o777 == mode
