"""state.py contract tests — docs/specs/m1-tests.md §2 (m1.md §3.1).

Hermetic: platformdirs is monkeypatched into tmp_path so default_state_dir
never touches the real user state directory.
"""

import hashlib
import re
from pathlib import Path

import platformdirs

from glyphon.state import default_state_dir, repo_store_dir


def test_default_state_dir(tmp_path, monkeypatch):
    fake_root = tmp_path / "state"
    monkeypatch.setattr(
        platformdirs, "user_state_dir", lambda appname, **kw: str(fake_root / appname)
    )
    # cover `from platformdirs import user_state_dir` style imports too
    monkeypatch.setattr(
        "glyphon.state.user_state_dir",
        lambda appname, **kw: str(fake_root / appname),
        raising=False,
    )

    p = default_state_dir()

    assert isinstance(p, Path)
    assert p.name == "glyphon"
    assert p == fake_root / "glyphon"


def test_repo_store_dir_deterministic(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    state = tmp_path / "state"

    a = repo_store_dir(repo, state)
    b = repo_store_dir(repo, state)

    assert a == b
    assert a.parent == state / "repos"
    assert re.fullmatch(r"[0-9a-f]{16}", a.name)
    # spec-pinned hash: sha256 of the absolute repo path, first 16 hex chars
    assert a.name == hashlib.sha256(str(repo.absolute()).encode("utf-8")).hexdigest()[:16]
    # "Does not create"
    assert not a.exists()


def test_distinct_repos_get_distinct_leaves(tmp_path):
    state = tmp_path / "state"
    r1 = tmp_path / "repo-one"
    r2 = tmp_path / "repo-two"
    r1.mkdir()
    r2.mkdir()

    assert repo_store_dir(r1, state).name != repo_store_dir(r2, state).name
