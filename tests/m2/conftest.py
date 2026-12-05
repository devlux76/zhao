"""Shared fixtures for the M2.1 suite (docs/specs/m2-tests.md §§1–3).

Hermetic: fixture repos and stores live under pytest's tmp_path only; no
network, no services. Reuses the M1 canonical proj builders (m1.conftest)
and its independent live-tree oracle for splice ground truth.

This module imports NO zhao.write / zhao.journal code: those modules
do not exist yet (red-first), and a conftest import error would take the
whole m2 package down with them. The write/journal test modules import
them at top level and fail collection until M2.1 lands; the search-fix
module targets the EXISTING read.search and fails on behavior.
"""

import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import StdioServerParameters

from zhao.indexer import index_repo
from zhao.read import activate_repo
from zhao.state import repo_store_dir

# Reuse the M1 builders + the state_dir fixture (imported fixtures are
# discovered by pytest exactly like locally defined ones; m1 tests already
# import helpers from m1.conftest the same way).
from m1.conftest import FIXTURE_SOURCES, _write_proj, state_dir  # noqa: F401

# --- write-suite fixture corpus -------------------------------------------
# The canonical M1 proj plus two files: arith.py carries the spec's `add`
# function (m2-tests §1 "add fn", code "return a - b") and a following `sub`
# so length-changing splices shift a later symbol's ranges; caller.py is a
# cross-file importer so apply/undo reindexing must refresh USES (m2-tests
# §2 "apply reindexes"). Ground truth probed: 6 files, 12 symbols,
# uses("add") == [caller.py/use_add] before AND after a reindex.

ARITH_BYTES = (
    b"def add(a, b):\n"
    b"    return a + b\n"
    b"\n"
    b"def sub(a, b):\n"
    b"    return a - b\n"
)

CALLER_BYTES = (
    b"from arith import add\n"
    b"\n"
    b"def use_add():\n"
    b"    return add(1, 2)\n"
)

WRITE_SOURCES = dict(FIXTURE_SOURCES) | {
    "arith.py": ARITH_BYTES,
    "caller.py": CALLER_BYTES,
}


@pytest.fixture
def write_proj(tmp_path):
    """Canonical proj + arith.py + caller.py, git-initialized (the m1 proj
    builder pattern: git ls-files walk branch)."""
    root = tmp_path / "proj"
    _write_proj(root, WRITE_SOURCES)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    return root


@pytest.fixture
def repo(write_proj, state_dir):
    """Activated + indexed write-suite repo (one ladybug handle per store)."""
    r = activate_repo(write_proj, state_dir=state_dir)
    index_repo(write_proj, r.graph)
    return r


@pytest.fixture
def build_indexed_repo(tmp_path):
    """Factory: build + index a hermetic repo from arbitrary sources.

    Each call gets a fresh root + state dir (never reopen a ladybug store:
    two handles corrupt it). No .git — the os.walk branch, like m1's
    chain_repo. Used for the CRLF/tabs/UTF-8 variant files and the manual
    journal case.
    """
    counter = 0

    def _build(sources, name=None):
        nonlocal counter
        counter += 1
        name = name or f"repo{counter}"
        root = tmp_path / name
        _write_proj(root, sources)
        r = activate_repo(root, state_dir=tmp_path / f"{name}-state")
        index_repo(root, r.graph)
        return r

    return _build


# --- journal observation helpers -------------------------------------------
# m2.md §3.2: open_journal(store_dir) keeps <store>/journal.db. The ladybug
# store is a FILE at repo_store_dir(...) (probed on 0.22.3), so the store
# DIRECTORY is its parent. Discovery below prefers an actually-present
# journal.db anywhere under the caller-provided state dir (layout-agnostic,
# hermetic); the parent-of-store-file convention is the fallback when no
# journal exists yet (the no-history case). Flagged in the tester report.


def find_journal_db(root: Path) -> Path | None:
    dbs = sorted(Path(root).rglob("journal.db"))
    return dbs[0] if dbs else None


def journal_dir(repo, state_dir: Path) -> Path:
    db = find_journal_db(state_dir)
    if db is not None:
        return db.parent
    return repo_store_dir(repo.root, state_dir).parent


def journal_entries(root: Path) -> int:
    """Total rows across all tables of every journal.db under root; 0 when
    none exists. Schema-agnostic observation of "no journal entry"
    (m2-tests §2) — the journal schema is not pinned by the spec."""
    total = 0
    for db in sorted(Path(root).rglob("journal.db")):
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            tables = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for t in tables:
                total += con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        finally:
            con.close()
    return total


# --- M2.2 MCP conformance fixture (m2-tests.md §4) ---------------------------


@pytest.fixture
def mcp_env(tmp_path):
    """Tmp repo corpus + a hermetic stdio server parameter set.

    Only writes files; the SERVER opens + indexes on activate_repo. root is
    the git-initialized write-suite proj (6 files); root2 is a distinct
    one-file repo (os.walk branch) for the re-activation switch case.
    """
    root = tmp_path / "proj"
    _write_proj(root, WRITE_SOURCES)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    root2 = tmp_path / "proj2"
    _write_proj(root2, {"solo.py": b"def solo():\n    return 0\n"})
    state = tmp_path / "state"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "zhao.mcp_server"],
        env={"ZHAO_STATE_DIR": str(state), "ZHAO_PYTHON_TARGET": "3.14"},
        cwd=str(tmp_path),
    )
    return SimpleNamespace(root=root, root2=root2, state=state, params=params)
