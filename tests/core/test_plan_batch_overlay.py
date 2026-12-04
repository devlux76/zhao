"""Overlay-aware batch planning: tx.plan_batch against a staged transaction view."""

from __future__ import annotations

from pathlib import Path

from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import journal, tx

DISK = "def foo():\n    return 1\n"
OVERLAY = "def foo():\n    return 2\n\ndef bar():\n    return 3\n"


def _setup(tmp_path: Path, extra: dict[str, str] | None = None):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": DISK, **(extra or {})}, reg)
    return reg, repo


def test_plan_batch_without_overlay_matches_apply_batch_preview(tmp_path: Path):
    reg, repo = _setup(tmp_path)
    try:
        edits = [{"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 9"}]
        plans, deleted, err = tx.plan_batch(repo, edits, pack_registry=reg)
        assert err is None and deleted == []
        assert len(plans) == 1
        assert plans[0].path == "a.demo"
        assert plans[0].post_image == b"def foo():\n    return 9\n"
        preview = tx.apply_batch(repo, edits, apply=False, pack_registry=reg)
        assert preview["ok"] is True
        assert (repo.root / "a.demo").read_text() == DISK
    finally:
        repo.close()


def test_replace_body_on_overlay_symbol_plans_against_overlay(tmp_path: Path):
    reg, repo = _setup(tmp_path)
    try:
        overlay = {"a.demo": OVERLAY.encode()}
        edits = [{"op": "replace_body", "path": "a.demo", "name_path": "bar", "code": "return 4"}]
        plans, _, err = tx.plan_batch(repo, edits, pack_registry=reg, overlay=overlay)
        assert err is None
        assert plans[0].pre_image == OVERLAY.encode()
        post = plans[0].post_image.decode()
        assert "return 2" in post and "return 4" in post and "return 3" not in post
        assert (repo.root / "a.demo").read_text() == DISK
    finally:
        repo.close()


def test_revision_pin_checks_overlay_bytes_not_disk(tmp_path: Path):
    reg, repo = _setup(tmp_path)
    try:
        overlay = {"a.demo": OVERLAY.encode()}
        overlay_sha = journal.sha256_bytes(OVERLAY.encode())
        disk_sha = journal.sha256_bytes(DISK.encode())
        edits = [{"op": "replace_body", "path": "a.demo", "name_path": "bar", "code": "return 4"}]
        ok_plans, _, ok_err = tx.plan_batch(
            repo, edits, pack_registry=reg, overlay=overlay, revision=overlay_sha
        )
        assert ok_err is None and len(ok_plans) == 1
        _, _, stale = tx.plan_batch(
            repo, edits, pack_registry=reg, overlay=overlay, revision=disk_sha
        )
        assert stale is not None and stale["error"]["code"] == "stale_revision"
    finally:
        repo.close()


def test_create_file_on_overlay_only_path_is_already_exists(tmp_path: Path):
    reg, repo = _setup(tmp_path)
    try:
        overlay = {"b.demo": b"staged\n"}
        edits = [{"op": "create_file", "path": "b.demo", "content": "new\n"}]
        plans, _, err = tx.plan_batch(repo, edits, pack_registry=reg, overlay=overlay)
        assert plans == []
        assert err is not None and err["error"]["code"] == "already_exists"
        assert not (repo.root / "b.demo").exists()
    finally:
        repo.close()


def test_create_file_overwrite_on_overlay_uses_overlay_as_pre_image(tmp_path: Path):
    reg, repo = _setup(tmp_path)
    try:
        overlay = {"a.demo": OVERLAY.encode()}
        edits = [{"op": "create_file", "path": "a.demo", "content": "A3\n", "overwrite": True}]
        plans, _, err = tx.plan_batch(repo, edits, pack_registry=reg, overlay=overlay)
        assert err is None and len(plans) == 1
        assert plans[0].pre_image == OVERLAY.encode()
        assert plans[0].post_image == b"A3\n"
        assert plans[0].expected_revision == journal.sha256_bytes(OVERLAY.encode())
        assert (repo.root / "a.demo").read_text() == DISK
    finally:
        repo.close()


def test_text_edit_plans_against_overlay_bytes(tmp_path: Path):
    reg, repo = _setup(tmp_path)
    try:
        overlay = {"a.demo": OVERLAY.encode()}
        edits = [{"op": "text_edit", "path": "a.demo", "find": "return 2", "replace": "return 5"}]
        plans, _, err = tx.plan_batch(repo, edits, pack_registry=reg, overlay=overlay)
        assert err is None and len(plans) == 1
        assert plans[0].pre_image == OVERLAY.encode()
        assert b"return 5" in plans[0].post_image and b"return 3" in plans[0].post_image
        assert (repo.root / "a.demo").read_text() == DISK
    finally:
        repo.close()
