"""Regression for bug aade73d (issue #7): legacy shared-journal migration must
QUARANTINE foreign entries, never auto-assign them to the first activating repo.

The filed hazard: two repos (clones/worktrees) sharing ONE state dir can hold
IDENTICAL post-edit bytes at the same relative path while their pre-images
differ. Legacy shared entries carry no repo attribution, so auto-assigning them
lets a FOREIGN entry's post_revision pass undo's stale-revision gate and restore
the FOREIGN pre_image — wrong-repo corruption.

These tests build that exact scenario (identical POST, different PRE, one shared
journal holding both entries), activate in BOTH orders, and assert:
  * neither repo's undo restores the other's pre_image (no cross-repo corruption),
  * per-repo undo of a legacy entry is unknown_target (not auto-available),
  * the quarantine artifact preserves BOTH legacy entries (no data loss).

RED under the old auto-assign migration; GREEN under quarantine. Hermetic:
fixture repos/stores live under tmp_path only; the library case opens sqlite
only (never a Ladybug handle), the MCP case drives one server per repo.
"""

import hashlib
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import StdioServerParameters

from zhao.journal import open_journal, open_repo_journal, record
from m2.mcp_util import call, connected, ok, run

# Identical POST-image reached from DIFFERENT pre-images in the two repos.
POST = b"def add(a, b):\n    return a * b\n"
PRE_A = b"def add(a, b):\n    return a + b\n"
PRE_B = b"def add(a, b):\n    return a - b\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mkrepo(root: Path, source: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "arith.py").write_bytes(source)
    return root


def _params(root: Path, state: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "zhao.mcp_server"],
        env={"ZHAO_STATE_DIR": str(state), "ZHAO_PYTHON_TARGET": "3.14"},
        cwd=str(root.parent),
    )


def _legacy_env(tmp_path):
    """Two repos at the SAME post-image; one shared journal holding both edits."""
    state = tmp_path / "state"
    a = _mkrepo(tmp_path / "repo_a", POST)
    b = _mkrepo(tmp_path / "repo_b", POST)
    j = open_journal(state / "repos")  # the OLD shared location
    # A's edit recorded first, B's second: LIFO auto-assign would hand the first
    # activating repo the FOREIGN (B) entry whose post_revision matches its disk.
    record(j, "legacy-a", "arith.py", PRE_A, _sha(PRE_A), _sha(POST))
    record(j, "legacy-b", "arith.py", PRE_B, _sha(PRE_B), _sha(POST))
    j.conn.close()
    return SimpleNamespace(a=a, b=b, state=state,
                           params_a=_params(a, state), params_b=_params(b, state))


def _activate_and_undo(params, root):
    """One server lifecycle: activate + attempt an applied undo (raw result)."""
    async def body():
        async with connected(params) as (session, _):
            await ok(session, "activate_repo", {"path": str(root)})
            return await call(session, "undo", {"path": "arith.py", "apply": True})
    return run(body())


def _quarantine_rows(state):
    """Every legacy row preserved in the quarantine artifact(s), insertion order."""
    rows = []
    for q in sorted((state / "repos").glob("journal.db.quarantine*")):
        con = sqlite3.connect(f"file:{q}?mode=ro", uri=True)
        try:
            rows += con.execute(
                "SELECT batch_id, path, pre_image, pre_revision, post_revision "
                "FROM undo_entries ORDER BY id"
            ).fetchall()
        finally:
            con.close()
    return rows


@pytest.mark.parametrize("a_first", [True, False], ids=["a_then_b", "b_then_a"])
def test_legacy_journal_quarantined_no_cross_repo_undo(tmp_path, a_first):
    env = _legacy_env(tmp_path)
    order = [(env.params_a, env.a), (env.params_b, env.b)]
    if not a_first:
        order.reverse()

    # Activate + undo each repo in the chosen order. A legacy entry must NOT be
    # auto-available: undo refuses unknown_target and leaves the bytes intact.
    for params, root in order:
        is_error, payload = _activate_and_undo(params, root)
        assert is_error is True, f"legacy undo must refuse, got: {payload}"
        assert payload["error"]["code"] == "unknown_target", payload
        assert (root / "arith.py").read_bytes() == POST  # no foreign restore

    # Neither repo was corrupted with the OTHER repo's pre-image.
    assert (env.a / "arith.py").read_bytes() == POST
    assert (env.b / "arith.py").read_bytes() == POST
    assert (env.a / "arith.py").read_bytes() != PRE_B
    assert (env.b / "arith.py").read_bytes() != PRE_A

    # Quarantine preserved BOTH legacy entries verbatim (no data loss).
    rows = _quarantine_rows(env.state)
    assert len(rows) == 2, rows
    by_batch = {r[0]: r for r in rows}
    assert by_batch["legacy-a"][2] == PRE_A
    assert by_batch["legacy-b"][2] == PRE_B
    assert by_batch["legacy-a"][3] == _sha(PRE_A)
    assert by_batch["legacy-b"][3] == _sha(PRE_B)
    # The shared journal.db is consumed (never replayed).
    assert not (env.state / "repos" / "journal.db").exists()


def test_migration_quarantines_and_per_repo_starts_clean(tmp_path):
    """Library-level: open_repo_journal quarantines the shared journal and the
    per-repo journal starts EMPTY (no auto-assign). sqlite only, no Ladybug."""
    state = tmp_path / "state"
    shared_dir = state / "repos"
    j = open_journal(shared_dir)
    record(j, "legacy-a", "arith.py", PRE_A, _sha(PRE_A), _sha(POST))
    record(j, "legacy-b", "arith.py", PRE_B, _sha(PRE_B), _sha(POST))
    j.conn.close()

    store_file = shared_dir / "deadbeefdeadbeef"  # a Ladybug store FILE leaf
    repo_j = open_repo_journal(store_file)
    try:
        n = repo_j.conn.execute("SELECT COUNT(*) FROM undo_entries").fetchone()[0]
        assert n == 0  # per-repo journal starts clean: no auto-assign
    finally:
        repo_j.conn.close()

    assert not (shared_dir / "journal.db").exists()  # consumed, never replayed
    rows = _quarantine_rows(state)
    assert len(rows) == 2
    assert {r[0] for r in rows} == {"legacy-a", "legacy-b"}
