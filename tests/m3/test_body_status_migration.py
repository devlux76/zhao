"""Bug 914582b: stores built before Symbol.body_status existed must upgrade.

Real agent stores (the Mirai Elixir repo) were written by main 67a1ede. The
store is built here by THAT code (``git archive`` of its src, run in a
subprocess with PYTHONPATH pointing at it), then opened and indexed in-process
with the current code. Hermetic apart from reading this repo's git objects.
"""

import gc
import os
import subprocess
import sys
from pathlib import Path

import pytest

from m1.conftest import _write_proj
from zhao.graph import _rows, open_graph
from zhao.indexer import index_repo
from zhao.read import activate_repo
from zhao.state import repo_store_dir
from zhao.stamp import ELIXIR_EXTRACT_STAMP
from zhao.write import apply_replace_body, preview_replace_body

OLD_REV = "67a1ede"  # main before body_status
REPO_ROOT = Path(__file__).resolve().parents[2]

EX_SOURCE = (
    b"defmodule M do\n"
    b"  def normal(x) do\n"
    b"    x + 1\n"
    b"  end\n"
    b"  def empty(x) do\n"
    b"  end\n"
    b"  def multi(1) do\n"
    b"    :one\n"
    b"  end\n"
    b"  def multi(x), do: x\n"
    b"end\n"
)
PY_SOURCE = b"def f(x):\n    return x + 1\n"
SOURCES = {"lib/m.ex": EX_SOURCE, "py/p.py": PY_SOURCE}

EXPECTED_EX = {"M/normal/1": "ok", "M/empty/1": "empty", "M/multi/1": "ambiguous"}

OLD_INDEX = (
    "import sys\n"
    "from pathlib import Path\n"
    "import zhao\n"
    "assert Path(zhao.__file__).resolve().is_relative_to(Path(sys.argv[3]).resolve()), "
    "zhao.__file__\n"
    "from zhao.read import activate_repo\n"
    "from zhao.indexer import index_repo\n"
    "r = activate_repo(Path(sys.argv[1]), state_dir=Path(sys.argv[2]))\n"
    "rep = index_repo(Path(sys.argv[1]), r.graph)\n"
    "print(rep.indexed)\n"
)


def _export_old_src(dest: Path) -> Path:
    dest.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", OLD_REV, "src"],
        check=True, capture_output=True, timeout=120,
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True, timeout=120)
    assert not (dest / "src/zhao/stamp.py").exists()  # really the pre-change code
    return dest / "src"


@pytest.fixture
def old_store(tmp_path):
    """A repo + state dir whose store was written by main 67a1ede."""
    old_src = _export_old_src(tmp_path / "old")
    root = tmp_path / "repo"
    state = tmp_path / "state"
    _write_proj(root, SOURCES)
    env = {**os.environ, "PYTHONPATH": str(old_src)}
    proc = subprocess.run(
        [sys.executable, "-c", OLD_INDEX, str(root), str(state), str(old_src)],
        env=env, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "2"
    return root, state


def _symbol_statuses(g) -> dict:
    return {
        (r[0], r[1]): r[2]
        for r in _rows(g, "MATCH (s:Symbol) RETURN s.file, s.name_path, s.body_status")
    }


def _stamp(g):
    return _rows(g, "MATCH (m:Meta {k: 'elixir_extract'}) RETURN m.v")


def _elixir_hashes(g):
    return _rows(g, "MATCH (f:File) WHERE f.lang = 'elixir' RETURN f.sha256")


def test_old_store_has_no_body_status_column(old_store):
    root, state = old_store
    g = open_graph(repo_store_dir(root, state))
    with pytest.raises(Exception, match="body_status"):
        _rows(g, "MATCH (s:Symbol) RETURN s.body_status")


def test_migration_backfills_and_reextracts_once(old_store):
    root, state = old_store
    repo = activate_repo(root, state_dir=state)
    g = repo.graph

    # Open alone: column added, stamp recorded, Elixir hashes cleared.
    assert _stamp(g) == [[ELIXIR_EXTRACT_STAMP]]
    assert _elixir_hashes(g) == [[""]]
    before = _symbol_statuses(g)
    assert {k: v for k, v in before.items() if k[0] == "py/p.py"} == {("py/p.py", "f"): "ok"}

    # Index: only the Elixir file is re-extracted.
    assert index_repo(root, g).indexed == 1
    after = _symbol_statuses(g)
    assert None not in after.values(), after
    assert after[("py/p.py", "f")] == "ok"
    for name_path, want in EXPECTED_EX.items():
        assert after[("lib/m.ex", name_path)] == want, name_path
    assert after[("lib/m.ex", "M")] == "ok"


def test_second_open_is_a_noop(old_store):
    root, state = old_store
    first = activate_repo(root, state_dir=state)
    assert index_repo(root, first.graph).indexed == 1
    snapshot = _symbol_statuses(first.graph)
    hashes = _elixir_hashes(first.graph)
    del first
    gc.collect()

    again = activate_repo(root, state_dir=state)
    assert _stamp(again.graph) == [[ELIXIR_EXTRACT_STAMP]]
    assert _elixir_hashes(again.graph) == hashes != [[""]]  # not cleared again
    assert index_repo(root, again.graph).indexed == 0
    assert _symbol_statuses(again.graph) == snapshot


def test_replace_body_after_migration(old_store):
    root, state = old_store
    repo = activate_repo(root, state_dir=state)
    index_repo(root, repo.graph)

    empty = preview_replace_body(repo, "lib/m.ex", "M/empty/1", ":new")
    multi = preview_replace_body(repo, "lib/m.ex", "M/multi/1", ":new")
    assert (empty.ok, empty.error_code) == (False, "empty_body")
    assert (multi.ok, multi.error_code) == (False, "ambiguous_target")
    assert apply_replace_body(repo, "lib/m.ex", "M/empty/1", ":new").applied is False
    assert (root / "lib/m.ex").read_bytes() == EX_SOURCE

    ok = apply_replace_body(repo, "lib/m.ex", "M/normal/1", "x + 2")
    assert ok.applied is True, ok
    assert (root / "lib/m.ex").read_bytes() == EX_SOURCE.replace(b"x + 1", b"x + 2")

    py = apply_replace_body(repo, "py/p.py", "f", "return x + 2")
    assert py.applied is True, py
    assert (root / "py/p.py").read_bytes() == PY_SOURCE.replace(b"x + 1", b"x + 2")


def test_open_before_index_refuses_elixir_as_stale(old_store):
    """Between the upgrade open and the re-index, Elixir rows carry no status:
    writes refuse (never splice from old offsets); Python still works."""
    root, state = old_store
    repo = activate_repo(root, state_dir=state)

    res = preview_replace_body(repo, "lib/m.ex", "M/normal/1", "x + 2")
    assert (res.ok, res.error_code) == (False, "stale_revision")
    assert preview_replace_body(repo, "py/p.py", "f", "return x + 2").ok is True


def test_interrupted_migration_still_backfills(old_store):
    """A process that died after the ALTER but before the backfill leaves
    non-Elixir rows NULL; the next open must still backfill them."""
    root, state = old_store
    g = open_graph(repo_store_dir(root, state))
    g.conn.execute("ALTER TABLE Symbol ADD body_status STRING")
    g.conn.close()
    g.db.close()
    del g

    repo = activate_repo(root, state_dir=state)
    assert _symbol_statuses(repo.graph)[("py/p.py", "f")] == "ok"
    index_repo(root, repo.graph)
    assert None not in _symbol_statuses(repo.graph).values()
    assert preview_replace_body(repo, "py/p.py", "f", "return x + 2").ok is True
