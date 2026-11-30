"""Canonical active-root and symlink-safe edit-target containment.

Every edit op resolves its target against the repo root the CALLING session
activated. A path that escapes that root -- ``..`` traversal, an absolute
path into another checkout, an embedded NUL byte, or a symlink pointing
outside -- is refused instead of being silently read or written, because one
server may serve several clients with different active repos at once.

Containment decisions use metadata resolution only; no file content is read
and nothing is written on the target path.
"""

from __future__ import annotations

from pathlib import Path

OUTSIDE_ACTIVE_ROOT = "outside_active_root"


class OutsideRepoError(ValueError):
    """The resolved edit target is not inside the activated repo root."""

    code = OUTSIDE_ACTIVE_ROOT

    def __init__(self, path: str, root: Path) -> None:
        self.path = path
        self.root = str(root)
        super().__init__(
            f"path {path!r} is outside the active repo root {self.root!r}"
        )


def canonical_root(root: str | Path) -> Path:
    """The canonical (symlink-resolved) form of the activated root."""
    base = Path(root)
    try:
        return base.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise OutsideRepoError(str(root), base) from exc


def resolve_target(root: str | Path, path: str) -> tuple[str, Path]:
    """Resolve ``path`` under ``root``; return (repo-relative posix, write path).

    Containment is checked on the RESOLVED paths, so ``..`` components and
    symlinks cannot escape. The returned write path keeps the caller's root
    prefix (``root / rel``), which is exactly what the write layer uses.
    """
    base = Path(root)
    if "\x00" in str(path):
        raise OutsideRepoError(str(path), base)
    resolved_root = canonical_root(base)
    try:
        target = (resolved_root / str(path)).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        # An unresolvable path (symlink loop, permission error, ...) is a
        # containment refusal, not a raw exception escaping the wire.
        raise OutsideRepoError(str(path), base) from exc
    if target != resolved_root and not target.is_relative_to(resolved_root):
        raise OutsideRepoError(str(path), resolved_root)
    rel = target.relative_to(resolved_root).as_posix()
    if rel in ("", "."):
        raise OutsideRepoError(str(path), resolved_root)
    return rel, base / rel


def contains(root: str | Path, path: str) -> bool:
    """True when ``path`` resolves inside ``root`` (never raises)."""
    try:
        resolve_target(root, path)
    except OutsideRepoError:
        return False
    return True


__all__ = [
    "OUTSIDE_ACTIVE_ROOT",
    "OutsideRepoError",
    "canonical_root",
    "resolve_target",
    "contains",
]