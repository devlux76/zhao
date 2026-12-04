"""Retained versions wired into commit, undo and nav reads (#199 phase 3)."""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry
from zhao import journal, nav, plugins, store, tx
from zhao.plugins import PackRegistry

ORIG = "def foo():\n    return 1\n"
NEW = "def baz():\n    return 2\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    plugins.reset_registry(PackRegistry(packs={"txdemo": TxDemoPack()}))
    yield
    plugins.reset_registry(None)


@contextmanager
def _held_reader(repo: nav.Repo):
    """Hold a store.read_view open on another thread until the block exits."""
    entered, release = threading.Event(), threading.Event()

    def run() -> None:
        with store.read_view(repo.store):
            entered.set()
            release.wait(10)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert entered.wait(10)
    try:
        yield
    finally:
        release.set()
        t.join(10)


def test_commit_window_reader_uses_retained_pre_image(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": ORIG}, reg)
    try:
        original = ORIG.encode()
        store.retain_version(repo.store, original)
        # Simulate the committer writing disk before it publishes the snapshot.
        (repo.root / "a.demo").write_bytes(NEW.encode())
        with store.read_view(repo.store):
            out = nav.outline(repo, "a.demo", pack_registry=reg)
        assert out["revision"] == _sha(original)
        assert [s["name_path"] for s in out["symbols"]] == ["foo"]
    finally:
        repo.close()


def test_external_edit_without_retained_version_is_refused(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": ORIG}, reg)
    try:
        (repo.root / "a.demo").write_bytes(NEW.encode())
        with store.read_view(repo.store):
            with pytest.raises(nav.NavError) as exc:
                nav.outline(repo, "a.demo", pack_registry=reg)
        assert exc.value.code == "stale_revision"
    finally:
        repo.close()


def test_commit_retains_pre_image_for_open_reader(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": ORIG}, reg)
    try:
        original = ORIG.encode()
        with _held_reader(repo):
            res = tx.replace_body(repo, "a.demo", "foo", "return 2", apply=True, pack_registry=reg)
            assert res["ok"] is True and res["applied"] is True
            assert store.version_bytes(repo.store, _sha(original)) == original
        # A later commit with no live reader prunes the retained pre-image.
        again = tx.replace_body(repo, "a.demo", "foo", "return 3", apply=True, pack_registry=reg)
        assert again["ok"] is True
        assert store.version_bytes(repo.store, _sha(original)) is None
    finally:
        repo.close()


def test_undo_retains_post_edit_bytes_for_open_reader(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": ORIG}, reg)
    try:
        applied = tx.replace_body(repo, "a.demo", "foo", "return 2", apply=True, pack_registry=reg)
        assert applied["ok"] is True and applied["applied"] is True
        post = (repo.root / "a.demo").read_bytes()
        with _held_reader(repo):
            j = repo.open_journal()
            try:
                undo = journal.undo_last(j, repo.root, "a.demo", store=repo.store, pack_registry=reg)
            finally:
                journal.close_journal(j)
            assert undo.ok is True
            assert (repo.root / "a.demo").read_bytes() == ORIG.encode()
            assert store.version_bytes(repo.store, _sha(post)) == post
    finally:
        repo.close()
