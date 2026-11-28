"""Structural previews must address the same bytes that were indexed."""

import os

import pytest

from zhao.indexer import index_repo
from zhao.read import Repo, outline, status
from zhao.rename import preview_rename
from zhao.write import (
    file_revision,
    preview_batch,
    preview_delete,
    preview_insert_adjacent,
    preview_replace_body,
    preview_text_edit,
)

PATH = "swap.py"
TARGET = b"def target():\n    return 1\n\n"
OTHER = b"def otherx():\n    return 2\n\n"


@pytest.fixture
def swapped_repo(build_indexed):
    built = build_indexed({PATH: TARGET + OTHER})
    path = built.repo / PATH
    stat = path.stat()
    path.write_bytes(OTHER + TARGET)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    return Repo(built.g, built.repo)


@pytest.mark.parametrize(("preview", "args"), [
    (preview_replace_body, ("target", "return 3")),
    (preview_insert_adjacent, ("target", "before", "def added():\n    pass")),
    (preview_delete, ("target",)),
    (preview_rename, ("target", "changed")),
    (preview_batch, ([{"op": "replace_body", "name_path": "target", "code": "return 3"}],)),
])
@pytest.mark.parametrize("pin_current_disk", [False, True])
def test_structural_preview_refuses_stale_outline(swapped_repo, preview, args, pin_current_disk):
    revision = file_revision(swapped_repo, PATH) if pin_current_disk else None
    result = preview(swapped_repo, PATH, *args, revision=revision)
    assert not result.ok
    assert result.error_code == "stale_revision"
    assert result.candidates == [{"path": PATH, "name_path": "target", "range": [0, 26]}]
    assert result.diff == ""
    assert (swapped_repo.root / PATH).read_bytes() == OTHER + TARGET
    assert status(swapped_repo)["stale"] == [PATH]


@pytest.mark.parametrize(("preview", "args"), [
    (preview_text_edit, ("return 1", "return 3")),
    (preview_batch, ([{"op": "text_edit", "find": "return 1", "replace": "return 3"}],)),
])
def test_literal_preview_refuses_external_edit_without_a_pin(swapped_repo, preview, args):
    """No revision argument must still mean "the bytes I indexed" (bug:50)."""
    result = preview(swapped_repo, PATH, *args)
    assert not result.ok
    assert result.error_code == "stale_revision"
    assert result.diff == ""
    assert (swapped_repo.root / PATH).read_bytes() == OTHER + TARGET


def test_unpinned_text_edit_reports_staleness_before_matching(swapped_repo):
    result = preview_text_edit(swapped_repo, PATH, "no longer present", "return 3")
    assert not result.ok
    assert result.error_code == "stale_revision"
    assert (swapped_repo.root / PATH).read_bytes() == OTHER + TARGET


def test_text_edit_uses_live_bytes_without_outline(swapped_repo):
    result = preview_text_edit(
        swapped_repo, PATH, "return 1", "return 3",
        revision=file_revision(swapped_repo, PATH),
    )
    assert result.ok
    assert result.new_source == OTHER + TARGET.replace(b"return 1", b"return 3")


def test_stale_outline_cannot_rule_out_a_new_name(swapped_repo):
    (swapped_repo.root / PATH).write_bytes(OTHER + TARGET.replace(b"target", b"renamed"))
    result = preview_replace_body(swapped_repo, PATH, "renamed", "return 3")
    assert result.error_code == "stale_revision"
    assert result.candidates == []


def test_reindex_moves_ranges_after_same_stat_edit(swapped_repo):
    assert index_repo(swapped_repo.root, swapped_repo.graph).indexed == 1
    assert status(swapped_repo)["stale"] == []
    assert [symbol["name_path"] for symbol in outline(swapped_repo, PATH)] == ["otherx", "target"]
    result = preview_replace_body(swapped_repo, PATH, "target", "return 3")
    assert result.ok
    assert result.new_source == OTHER + TARGET.replace(b"return 1", b"return 3")
