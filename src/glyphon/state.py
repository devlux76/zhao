"""State directory + per-repo store paths (m1.md §3.1).

Hermetic: callers may pass an explicit state_dir; the default follows the
platform XDG state convention via platformdirs. Nothing here touches the
network.
"""

import hashlib
from pathlib import Path

from platformdirs import user_state_dir


def default_state_dir() -> Path:
    """platformdirs user state dir for "glyphon"; created on demand."""
    p = Path(user_state_dir("glyphon"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def repo_store_dir(repo: Path, state_dir: Path | None = None) -> Path:
    """<state>/repos/<sha256(abs repo path)[:16]>.

    Deterministic and collision-safe for distinct repos. Does not create.
    The hash is pinned to ``str(repo.absolute())`` (m1-tests.md §2).
    """
    state = default_state_dir() if state_dir is None else Path(state_dir)
    leaf = hashlib.sha256(str(Path(repo).absolute()).encode("utf-8")).hexdigest()[:16]
    return state / "repos" / leaf