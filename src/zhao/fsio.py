"""Contained, descriptor-relative I/O for the active repository.

``paths.resolve_target`` normalizes a caller path to a repo-relative one; every
subsequent repository read, write and remove goes through this module. Ancestors
are re-walked with ``O_NOFOLLOW`` at I/O time, so an ancestor swapped for an
escaping symlink after planning is refused instead of followed. Containment
refusals raise :class:`zhao.paths.OutsideRepoError` (``ContainmentError`` is the
concrete OSError-compatible subclass) and surface on the wire as
``outside_active_root``.
"""

from __future__ import annotations

import errno
import os
import stat
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO

from zhao import paths

_CONTAINMENT_ERRNOS = frozenset({errno.ELOOP, errno.ENOTDIR})


class ContainmentError(paths.OutsideRepoError, OSError):
    """A path escaped the active root while walking or opening it."""

    def __init__(self, path: str, root: Path) -> None:
        paths.OutsideRepoError.__init__(self, path, root)
        # Keep checks/rename skip paths working: they treat ELOOP/ENOTDIR as
        # "not a readable repo file" rather than a hard error.
        self.errno = errno.ELOOP


def _outside(root: str | Path, rel: str) -> ContainmentError:
    return ContainmentError(str(rel), Path(root))


def _translate(exc: OSError, root: Path, rel: str) -> Exception:
    """Map a symlink/ancestor refusal onto ``OutsideRepoError``."""
    if exc.errno in _CONTAINMENT_ERRNOS:
        return _outside(root, rel)
    return exc


def contained_parts(root: str | Path, rel: str | Path) -> tuple[Path, tuple[str, ...]]:
    """Lexically split ``rel`` into root-relative components; refuse escapes."""
    text = str(rel)
    if "\x00" in text:
        raise _outside(root, text)
    root_abs = Path(os.path.abspath(root))
    target_abs = Path(os.path.abspath(root_abs / text))
    try:
        relative = target_abs.relative_to(root_abs)
    except ValueError as exc:
        raise _outside(root_abs, str(rel)) from exc
    parts = relative.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise _outside(root_abs, str(rel))
    return root_abs, parts


def _open_parent(root: Path, parts: Sequence[str], *, create: bool) -> int:
    """Open ``parts[:-1]`` under ``root`` with ``O_NOFOLLOW`` traversal."""
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=directory)
                except FileExistsError:
                    pass
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def contained_open(root: str | Path, rel: str | Path) -> BinaryIO:
    """Open ``rel`` for streaming reads without following symlinks."""
    root_abs, parts = contained_parts(root, rel)
    try:
        parent = _open_parent(root_abs, parts, create=False)
    except OSError as exc:
        raise _translate(exc, root_abs, str(rel))
    try:
        try:
            fd = os.open(
                parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
        except OSError as exc:
            raise _translate(exc, root_abs, str(rel))
    finally:
        os.close(parent)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _outside(root_abs, str(rel))
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def contained_read(root: str | Path, rel: str | Path) -> bytes:
    """Read a contained regular file completely."""
    with contained_open(root, rel) as fh:
        return fh.read()


def _fsync_dir(fd: int) -> None:
    """Best-effort parent-directory fsync (ignored where unsupported)."""
    try:
        os.fsync(fd)
    except OSError:
        pass


def contained_write(root: str | Path, rel: str | Path, data: bytes) -> None:
    """Replace ``rel`` via a contained tmp+fsync+``os.replace``, keeping mode."""
    root_abs, parts = contained_parts(root, rel)
    try:
        parent = _open_parent(root_abs, parts, create=True)
    except OSError as exc:
        raise _translate(exc, root_abs, str(rel))
    tmp_name = f".{parts[-1]}.{uuid.uuid4().hex}.tmp"
    try:
        try:
            existing = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            mode = None
        else:
            if stat.S_ISLNK(existing.st_mode):
                raise _outside(root_abs, str(rel))
            mode = stat.S_IMODE(existing.st_mode) if stat.S_ISREG(existing.st_mode) else None
        try:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent,
            )
        except OSError as exc:
            raise _translate(exc, root_abs, str(rel))
        try:
            with os.fdopen(fd, "wb") as fh:
                if mode is not None:
                    os.fchmod(fh.fileno(), mode)
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
            _fsync_dir(parent)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=parent)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(parent)


def contained_remove(
    root: str | Path, rel: str | Path, *, missing_ok: bool = False
) -> None:
    """Unlink ``rel`` under ``root`` without following symlinks."""
    root_abs, parts = contained_parts(root, rel)
    try:
        parent = _open_parent(root_abs, parts, create=False)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    except OSError as exc:
        raise _translate(exc, root_abs, str(rel))
    try:
        try:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if missing_ok:
                return
            raise
        if stat.S_ISLNK(info.st_mode):
            raise _outside(root_abs, str(rel))
        try:
            os.unlink(parts[-1], dir_fd=parent)
        except FileNotFoundError:
            if not missing_ok:
                raise
        except OSError as exc:
            raise _translate(exc, root_abs, str(rel))
        else:
            _fsync_dir(parent)
    finally:
        os.close(parent)


__all__ = [
    "ContainmentError",
    "contained_parts",
    "contained_open",
    "contained_read",
    "contained_write",
    "contained_remove",
]