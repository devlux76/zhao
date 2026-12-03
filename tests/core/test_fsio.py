"""Contained-I/O choke point: escape matrix for read, write and remove."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from zhao import fsio, paths


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "f.txt").write_bytes(b"inside")
    (root / "real.txt").write_bytes(b"real")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_bytes(b"outside")
    return root, outside


def _escape(root: Path, outside: Path, kind: str) -> None:
    if kind == "ancestor":
        (root / "sub").rename(root / "sub-real")
        (root / "sub").symlink_to(outside, target_is_directory=True)
    elif kind == "final":
        (root / "sub" / "f.txt").unlink()
        (root / "sub" / "f.txt").symlink_to(outside / "f.txt")
    elif kind == "in_root":
        (root / "sub" / "f.txt").unlink()
        (root / "sub" / "f.txt").symlink_to(root / "real.txt")


CASES = [
    ("ancestor", "sub/f.txt"),
    ("final", "sub/f.txt"),
    ("in_root", "sub/f.txt"),
    ("dotdot", "../outside/f.txt"),
    ("nul", "sub/\x00f.txt"),
]


@pytest.mark.parametrize("kind, rel", CASES)
@pytest.mark.parametrize("op", ["read", "write", "remove"])
def test_containment_matrix(tmp_path: Path, op: str, kind: str, rel: str):
    root, outside = _repo(tmp_path)
    _escape(root, outside, kind)
    outside_before = (outside / "f.txt").read_bytes()
    real_before = (root / "real.txt").read_bytes()

    with pytest.raises(paths.OutsideRepoError):
        if op == "read":
            fsio.contained_read(root, rel)
        elif op == "write":
            fsio.contained_write(root, rel, b"pwned")
        else:
            fsio.contained_remove(root, rel)

    assert (outside / "f.txt").read_bytes() == outside_before
    assert (root / "real.txt").read_bytes() == real_before


def test_read_write_remove_regular_paths(tmp_path: Path):
    root, _outside = _repo(tmp_path)
    target = root / "sub" / "f.txt"
    target.chmod(0o640)

    assert fsio.contained_read(root, "sub/f.txt") == b"inside"

    fsio.contained_write(root, "sub/f.txt", b"after\n")
    assert target.read_bytes() == b"after\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640

    fsio.contained_write(root, "new/dir/created.txt", b"new\n")
    assert (root / "new" / "dir" / "created.txt").read_bytes() == b"new\n"

    fsio.contained_remove(root, "sub/f.txt")
    assert not target.exists()
    fsio.contained_remove(root, "sub/f.txt", missing_ok=True)
    with pytest.raises(FileNotFoundError):
        fsio.contained_remove(root, "sub/f.txt")