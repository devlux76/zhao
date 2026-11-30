"""Canonical root and symlink-safe containment (issues #57, v2 slice 1A)."""

from __future__ import annotations

from pathlib import Path

import pytest

from zhao.paths import (
    OUTSIDE_ACTIVE_ROOT,
    OutsideRepoError,
    canonical_root,
    contains,
    resolve_target,
)


def test_canonical_root_resolves_symlinked_root(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    assert canonical_root(link) == real.resolve()
    assert canonical_root(real) == real.resolve()


def test_resolve_target_returns_relative_posix_and_write_path(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()

    rel, write_path = resolve_target(root, "pkg/core.txt")

    assert rel == "pkg/core.txt"
    assert write_path == root / "pkg" / "core.txt"


def test_inner_dotdot_that_stays_inside_is_allowed(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()

    rel, _ = resolve_target(root, "pkg/../config.toml")

    assert rel == "config.toml"


def test_parent_traversal_is_refused(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(OutsideRepoError) as caught:
        resolve_target(root, "../outside.txt")

    assert caught.value.code == OUTSIDE_ACTIVE_ROOT
    assert caught.value.path == "../outside.txt"


def test_external_absolute_path_is_refused(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "elsewhere" / "file.txt"
    outside.parent.mkdir()
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(OutsideRepoError):
        resolve_target(root, str(outside))


def test_symlink_escape_is_refused(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (root / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OutsideRepoError):
        resolve_target(root, "escape/secret.txt")


def test_symlink_to_an_outside_file_is_refused(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (root / "alias.txt").symlink_to(outside)

    with pytest.raises(OutsideRepoError):
        resolve_target(root, "alias.txt")


def test_symlink_inside_root_is_allowed(tmp_path: Path):
    root = tmp_path / "repo"
    (root / "real").mkdir(parents=True)
    (root / "real" / "file.txt").write_text("data", encoding="utf-8")
    (root / "alias").symlink_to(root / "real", target_is_directory=True)

    rel, write_path = resolve_target(root, "alias/file.txt")

    assert rel == "real/file.txt"
    assert write_path == root / "real" / "file.txt"


def test_embedded_null_is_refused(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()

    with pytest.raises(OutsideRepoError) as caught:
        resolve_target(root, "safe\x00.txt")

    assert caught.value.code == OUTSIDE_ACTIVE_ROOT


def test_root_itself_is_not_an_edit_target(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()

    with pytest.raises(OutsideRepoError):
        resolve_target(root, ".")


def test_contains_never_raises(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    assert contains(root, "inner.txt")
    assert not contains(root, "../outside")
    assert not contains(root, str(outside))


def test_refusals_leave_unrelated_directories_untouched(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("unchanged", encoding="utf-8")
    before = sorted(p.name for p in outside.iterdir())

    for candidate in ("../outside/sentinel.txt", str(sentinel), "missing\x00"):
        with pytest.raises(OutsideRepoError):
            resolve_target(root, candidate)

    assert sorted(p.name for p in outside.iterdir()) == before
    assert sentinel.read_text(encoding="utf-8") == "unchanged"
    assert list(root.iterdir()) == []