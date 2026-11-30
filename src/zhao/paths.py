"""Edit-target containment (issue #57).

Every edit op resolves its target against the repo root the CALLING session
activated. A path that escapes that root — ``..`` traversal, an absolute path
into another worktree, or a symlink pointing outside — is refused instead of
being silently written, because the MCP server may serve several clients with
different active repos at once.
"""

from __future__ import annotations

from pathlib import Path


class OutsideRepoError(ValueError):
    """The resolved edit target is not inside the activated repo root."""

    def __init__(self, path: str, root: Path) -> None:
        self.path = path
        self.root = str(root)
        super().__init__(f"path {path!r} is outside the active repo root {self.root!r}")


def resolve_target(root: Path, path: str) -> tuple[str, Path]:
    """Resolve ``path`` under ``root``; return (repo-relative posix, write path).

    Containment is checked on the RESOLVED paths, so ``..`` components and
    symlinks cannot escape. The returned write path keeps the caller's root
    prefix (``root / rel``), which is exactly what the write layer uses.
    """
    base = Path(root)
    try:
        resolved_root = base.resolve()
        target = (resolved_root / path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        # An unresolvable path (embedded null, symlink loop, permission error)
        # is a containment refusal, not a raw exception escaping the wire.
        raise OutsideRepoError(path, base) from exc
    if target != resolved_root and not target.is_relative_to(resolved_root):
        raise OutsideRepoError(path, resolved_root)
    rel = target.relative_to(resolved_root).as_posix()
    return rel, base / rel