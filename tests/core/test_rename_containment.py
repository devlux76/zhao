"""Containment and index-freshness regressions for graph-checked rename."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from zhao import indexer, rename
from zhao.sdk import RenameContext, UncertaintySite

from tests.core.test_rename import RenameDemoPack, _reg, _setup


def _replace_with_escaping_symlink(repo_root: Path, rel: str, target: Path) -> None:
    path = repo_root / rel
    path.unlink()
    os.symlink(target, path)


class _ReadsEscapedPack(RenameDemoPack):
    """Uncertainty hook that reads a path supplied by the synthetic corpus."""

    def extra_rename_uncertainty(self, ctx: RenameContext) -> Iterable[UncertaintySite]:
        ctx.read_source("other.rpack")
        return ()


class _VerifierReadsPack(RenameDemoPack):
    """Verifier hook that forces analysis of a non-planned file."""

    def target_ids(self, file, name, plain_ids, analysis_for, hop_mapper):
        analysis_for("other.rpack")
        return plain_ids(file, name)


def _record_read_bytes(monkeypatch, reads: list[str]) -> None:
    real_read_bytes = Path.read_bytes

    def recording_read_bytes(self: Path) -> bytes:
        reads.append(str(self))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", recording_read_bytes)


def test_indexed_caller_replaced_by_escaping_symlink_refuses_without_read(
    tmp_path: Path, monkeypatch
):
    """A graph caller that now symlinks outside the active root is never read."""
    reg = _reg(RenameDemoPack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "caller.rpack": "import a: foo\ndef run(): call(foo)\n",
        },
        reg,
    )
    outside = tmp_path / "outside_caller.rpack"
    outside_text = "import a: foo\ndef run(): call(foo)\n"
    outside.write_text(outside_text, encoding="utf-8")
    try:
        _replace_with_escaping_symlink(repo.root, "caller.rpack", outside)
        reads: list[str] = []
        _record_read_bytes(monkeypatch, reads)

        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)

        assert res["ok"] is False
        assert res["error"]["code"] == "outside_active_root"
        assert res["error"]["path"] == "caller.rpack"
        assert str(outside) not in reads
        assert outside.read_text(encoding="utf-8") == outside_text
    finally:
        repo.close()


def test_uncertainty_read_source_refuses_escaping_symlink_without_read(
    tmp_path: Path, monkeypatch
):
    """The uncertainty callback's uncached read is contained like every other read."""
    reg = _reg(_ReadsEscapedPack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "other.rpack": "def z(): return 0\n",
        },
        reg,
    )
    outside = tmp_path / "outside.rpack"
    outside_text = "def z(): dynamic:foo\n"
    outside.write_text(outside_text, encoding="utf-8")
    try:
        _replace_with_escaping_symlink(repo.root, "other.rpack", outside)
        reads: list[str] = []
        _record_read_bytes(monkeypatch, reads)

        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)

        assert res["ok"] is False
        assert res["error"]["code"] == "outside_active_root"
        assert res["error"]["path"] == "other.rpack"
        assert str(outside) not in reads
        assert outside.read_text(encoding="utf-8") == outside_text
    finally:
        repo.close()


def test_pack_files_listing_escaping_symlink_refuses_without_read(tmp_path: Path):
    """A pack that scans the indexed language corpus cannot list an escaped path."""
    reg = _reg(RenameDemoPack(extra_unc=True))
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "other.rpack": "def z(): return 0\n",
        },
        reg,
    )
    outside = tmp_path / "outside.rpack"
    outside.write_text("def z(): dynamic:foo\n", encoding="utf-8")
    try:
        _replace_with_escaping_symlink(repo.root, "other.rpack", outside)

        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)

        assert res["ok"] is False
        assert res["error"]["code"] == "outside_active_root"
        assert res["error"]["path"] == "other.rpack"
    finally:
        repo.close()


def test_rename_verifier_refuses_escaped_nonplanned_file(
    tmp_path: Path, monkeypatch
):
    """The rename verifier never reads a non-planned file that escaped the root."""
    reg = _reg(_VerifierReadsPack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "caller.rpack": "import a: foo\ndef run(): call(foo)\n",
            "other.rpack": "def z(): return 0\n",
        },
        reg,
    )
    outside = tmp_path / "outside_other.rpack"
    outside_text = "def z(): return 0\n"
    outside.write_text(outside_text, encoding="utf-8")
    try:
        _replace_with_escaping_symlink(repo.root, "other.rpack", outside)
        reads: list[str] = []
        _record_read_bytes(monkeypatch, reads)

        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)

        assert res["ok"] is False
        assert res["error"]["code"] == "outside_active_root"
        assert res["error"]["path"] == "other.rpack"
        assert str(outside) not in reads
        assert outside.read_text(encoding="utf-8") == outside_text
    finally:
        repo.close()


def test_new_caller_in_previously_unrelated_file_refuses_stale_index(tmp_path: Path):
    """Drift outside the stored candidate set must refuse, not leave a new caller behind."""
    reg = _reg(RenameDemoPack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "unrelated.rpack": "def z(): return 0\n",
        },
        reg,
    )
    unrelated = repo.root / "unrelated.rpack"
    try:
        unrelated.write_text("import a: foo\ndef run(): call(foo)\n", encoding="utf-8")

        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", strict=True, pack_registry=reg)

        assert res["ok"] is False
        assert res["error"]["code"] in {"stale_revision", "scope_uncertain"}
        assert res["error"].get("path") == "unrelated.rpack"
        assert (repo.root / "a.rpack").read_text(encoding="utf-8") == "def foo(): return 1\n"

        # Reindexing the drifted file makes the new caller discoverable and renameable.
        indexer.index_paths(repo.root, repo.store, ["unrelated.rpack"], pack_registry=reg)
        applied = rename.apply_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)
        assert applied["ok"] is True and applied["applied"] is True
        assert "call(bar)" in unrelated.read_text(encoding="utf-8")
    finally:
        repo.close()

def test_drift_scan_refuses_escaped_stale_path(tmp_path: Path, monkeypatch):
    """An indexed file that now escapes the root is refused by the drift scan."""
    reg = _reg(RenameDemoPack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "drifted.rpack": "def z(): return 0\n",
        },
        reg,
    )
    outside = tmp_path / "outside_drifted.rpack"
    outside_text = "def z(): return 0\n"
    outside.write_text(outside_text, encoding="utf-8")
    try:
        _replace_with_escaping_symlink(repo.root, "drifted.rpack", outside)
        reads: list[str] = []
        _record_read_bytes(monkeypatch, reads)

        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)

        assert res["ok"] is False
        assert res["error"]["code"] == "outside_active_root"
        assert res["error"]["path"] == "drifted.rpack"
        assert str(outside) not in reads
        assert outside.read_text(encoding="utf-8") == outside_text
    finally:
        repo.close()

