"""Per-repo SQLite undo journal: retention, recovery and fault injection."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import zhao.indexer as zindexer
import zhao.store as zstore
from zhao import journal, paths
from zhao.plugins import PackInfo, PackRegistry
from zhao.sdk import Analysis, BaseLanguagePack, Extraction


class PlainPack(BaseLanguagePack):
    """Minimal pack so targeted reindexing has an indexed file to update."""

    language_id = "plain"
    display_name = "Plain"
    extensions = (".jnl",)

    def parse(self, path: str, source: bytes):
        return SimpleNamespace(path=path, source=source)

    def extract(self, tree, source: bytes) -> Extraction:
        return Extraction((), (), ())

    def analyze(self, tree) -> Analysis:
        bindings = SimpleNamespace(module_defs={}, module_other={},
                                   functions=(), classes=())
        return Analysis(bindings, ())

    def definition_name_range(self, tree, byte: int):
        return None

    def reference_name_node(self, node):
        return None


def _reg() -> PackRegistry:
    pack = PlainPack()
    info = PackInfo(pack.language_id, pack.display_name, pack.pack_version, pack.extensions)
    return PackRegistry({pack.language_id: pack}, (), infos={pack.language_id: info})


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(root: Path, rel: str, data: bytes) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def test_record_peek_undo_last_restores_and_reindexes(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    target = _write(root, "a.jnl", b"old\n")
    pre = target.read_bytes()
    target.write_bytes(b"new\n")
    post = target.read_bytes()
    j = journal.open_journal(tmp_path / "store")
    graph = None
    try:
        journal.record_batch(j, "b1", [journal.JournalEntry("a.jnl", _sha(post), pre, _sha(pre))])
        preview = journal.peek_last(j, root, "a.jnl")
        assert preview.ok and preview.revision == _sha(pre) and not preview.created
        graph, _ = zstore.open_store(tmp_path / "db", pack_registry=_reg())
        zindexer.index_repo(root, graph, pack_registry=_reg())
        result = journal.undo_last(j, root, "a.jnl", store=graph, pack_registry=_reg())
        assert result.ok and target.read_bytes() == pre
        stored = zstore.rows(graph, "MATCH (f:File {path: $p}) RETURN f.sha256",
                             {"p": "a.jnl"})[0][0]
        assert stored == _sha(pre)
        assert journal.peek_last(j, root, "a.jnl").error_code == "unknown_target"
    finally:
        if graph is not None:
            zstore.close_store(graph)
        journal.close_journal(j)


def test_created_file_undo_unlinks_and_refuses_when_tampered(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    target = _write(root, "created.jnl", b"created\n")
    post = target.read_bytes()
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "b1", [journal.JournalEntry("created.jnl", _sha(post))])
        preview = journal.peek_last(j, root, "created.jnl")
        assert preview.ok and preview.created and preview.revision is None
        target.write_bytes(b"tampered\n")
        refused = journal.undo_last(j, root, "created.jnl")
        assert refused.error_code == "stale_revision" and target.exists()
        target.write_bytes(post)
        result = journal.undo_last(j, root, "created.jnl")
        assert result.ok and result.created and not target.exists()
    finally:
        journal.close_journal(j)


def test_undo_batch_all_or_nothing_and_stale_gate(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    a = _write(root, "a.jnl", b"a0\n")
    b = _write(root, "b.jnl", b"b0\n")
    pre_a, pre_b = a.read_bytes(), b.read_bytes()
    a.write_bytes(b"a1\n")
    b.write_bytes(b"b1\n")
    post_a, post_b = a.read_bytes(), b.read_bytes()
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "b1", [
            journal.JournalEntry("a.jnl", _sha(post_a), pre_a, _sha(pre_a)),
            journal.JournalEntry("b.jnl", _sha(post_b), pre_b, _sha(pre_b)),
        ])
        assert journal.peek_batch(j, root, "b1").ok
        assert journal.undo_batch(j, root, "b1").ok
        assert a.read_bytes() == pre_a and b.read_bytes() == pre_b

        a.write_bytes(b"a2\n")
        b.write_bytes(b"b2\n")
        post_a, post_b = a.read_bytes(), b.read_bytes()
        journal.record_batch(j, "b2", [
            journal.JournalEntry("a.jnl", _sha(post_a), pre_a, _sha(pre_a)),
            journal.JournalEntry("b.jnl", _sha(post_b), pre_b, _sha(pre_b)),
        ])
        b.write_bytes(b"external\n")
        refused = journal.undo_batch(j, root, "b2")
        assert refused.error_code == "stale_revision"
        assert a.read_bytes() == b"a2\n"
    finally:
        journal.close_journal(j)


def test_batch_paths_is_metadata_only(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    a = _write(root, "a.jnl", b"a0\n")
    b = _write(root, "b.jnl", b"b0\n")
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "b1", [
            journal.JournalEntry("a.jnl", _sha(a.read_bytes())),
            journal.JournalEntry("b.jnl", _sha(b.read_bytes())),
        ])

        def no_read(target):
            raise AssertionError(f"batch_paths read {target}")

        monkeypatch.setattr(journal, "_read_image", no_read)
        assert journal.batch_paths(j, "b1") == ("a.jnl", "b.jnl")
        assert journal.batch_paths(j, "missing") == ()
    finally:
        journal.close_journal(j)


def test_write_failure_keeps_prior_valid_undo(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    old = _write(root, "old.jnl", b"old0\n")
    new = _write(root, "new.jnl", b"new0\n")
    pre_old, pre_new = old.read_bytes(), new.read_bytes()
    old.write_bytes(b"old1\n")
    new.write_bytes(b"new1\n")
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "b_old", [
            journal.JournalEntry("old.jnl", _sha(old.read_bytes()), pre_old, _sha(pre_old))])
        journal.record_batch(j, "b_new", [
            journal.JournalEntry("new.jnl", _sha(new.read_bytes()), pre_new, _sha(pre_new))])
        real_write = journal.atomic_write

        def flaky(path, data, *, root=None):
            if Path(path).name == "new.jnl":
                raise OSError("injected write failure")
            real_write(path, data, root=root)

        monkeypatch.setattr(journal, "atomic_write", flaky)
        assert journal.undo_last(j, root, "new.jnl").error_code == "write_failed"
        assert new.read_bytes() == b"new1\n"
        assert journal.undo_last(j, root, "old.jnl").ok
        assert old.read_bytes() == pre_old
        monkeypatch.setattr(journal, "atomic_write", real_write)
        assert journal.undo_last(j, root, "new.jnl").ok
    finally:
        journal.close_journal(j)


def test_rollback_failure_preserves_recoverable_rows(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    a = _write(root, "a.jnl", b"a0\n")
    b = _write(root, "b.jnl", b"b0\n")
    pre_a, pre_b = a.read_bytes(), b.read_bytes()
    a.write_bytes(b"a1\n")
    b.write_bytes(b"b1\n")
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "b1", [
            journal.JournalEntry("a.jnl", _sha(a.read_bytes()), pre_a, _sha(pre_a)),
            journal.JournalEntry("b.jnl", _sha(b.read_bytes()), pre_b, _sha(pre_b)),
        ])
        real_write = journal.atomic_write

        def flaky(path, data, *, root=None):
            name = Path(path).name
            if name == "a.jnl" and data == pre_a:
                raise OSError("injected restore failure")
            if name == "b.jnl" and data == b"b1\n":
                raise OSError("injected rollback failure")
            real_write(path, data, root=root)

        monkeypatch.setattr(journal, "atomic_write", flaky)
        result = journal.undo_batch(j, root, "b1")
        assert result.error_code == "rollback_failed"
        monkeypatch.setattr(journal, "atomic_write", real_write)
        b.write_bytes(b"b1\n")
        assert journal.undo_batch(j, root, "b1").ok
        assert a.read_bytes() == pre_a and b.read_bytes() == pre_b
    finally:
        journal.close_journal(j)


def test_retention_prunes_oldest_committed_batch(tmp_path: Path, monkeypatch):
    monkeypatch.setenv(journal.UNDO_ENTRIES_ENV, "2")
    root = tmp_path / "repo"
    root.mkdir()
    j = journal.open_journal(tmp_path / "store")
    try:
        for index in range(3):
            rel = f"f{index}.jnl"
            target = _write(root, rel, f"pre{index}\n".encode())
            pre = target.read_bytes()
            target.write_bytes(f"post{index}\n".encode())
            journal.record_batch(j, f"b{index}", [
                journal.JournalEntry(rel, _sha(target.read_bytes()), pre, _sha(pre))])
        assert journal.peek_last(j, root, "f0.jnl").error_code == "unknown_target"
        assert journal.peek_last(j, root, "f1.jnl").ok
        assert journal.peek_last(j, root, "f2.jnl").ok
    finally:
        journal.close_journal(j)


def test_atomic_write_preserves_mode(tmp_path: Path):
    target = tmp_path / "mode.jnl"
    target.write_bytes(b"before\n")
    target.chmod(0o640)
    journal.atomic_write(target, b"after\n")
    assert target.read_bytes() == b"after\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    root = tmp_path / "root"
    contained = root / "mode.jnl"
    contained.parent.mkdir()
    contained.write_bytes(b"before\n")
    contained.chmod(0o640)
    journal.atomic_write(contained, b"after\n", root=root)
    assert contained.read_bytes() == b"after\n"
    assert stat.S_IMODE(contained.stat().st_mode) == 0o640


def _swap_parent_for_escaping_symlink(root: Path, name: str, outside: Path) -> None:
    parent = root / name
    parent.rename(root / f"{name}-real")
    parent.symlink_to(outside, target_is_directory=True)


def test_contained_atomic_write_and_remove_refuse_swapped_parent(tmp_path: Path):
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = root / "sub" / "file.txt"
    journal.atomic_write(target, b"safe\n", root=root)
    outside_file = outside / "file.txt"
    outside_file.write_bytes(b"safe\n")

    _swap_parent_for_escaping_symlink(root, "sub", outside)

    with pytest.raises(OSError):
        journal.atomic_write(target, b"pwned\n", root=root)
    assert outside_file.read_bytes() == b"safe\n"
    assert sorted(p.name for p in outside.iterdir()) == ["file.txt"]

    with pytest.raises(OSError):
        journal.atomic_remove(target, root=root)
    assert outside_file.read_bytes() == b"safe\n"


def test_undo_refuses_parent_swapped_to_escaping_symlink(tmp_path: Path):
    root = tmp_path / "repo"
    target = _write(root, "sub/a.jnl", b"post\n")
    post = target.read_bytes()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "a.jnl"
    outside_file.write_bytes(post)
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "b1", [
            journal.JournalEntry("sub/a.jnl", _sha(post), b"pre\n", _sha(b"pre\n"))])
        _swap_parent_for_escaping_symlink(root, "sub", outside)
        result = journal.undo_last(j, root, "sub/a.jnl")
        assert result.error_code == "outside_active_root"
        assert outside_file.read_bytes() == post
    finally:
        journal.close_journal(j)


def test_write_escape_maps_to_outside_active_root(tmp_path: Path):
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    _swap_parent_for_escaping_symlink(root, "sub", outside)
    with pytest.raises(paths.OutsideRepoError):
        journal.atomic_write(root / "sub" / "f.txt", b"x", root=root)


def test_undo_read_refuses_escaping_symlink(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    target = _write(root, "post.jnl", b"post\n")
    outside = tmp_path / "outside.jnl"
    outside.write_bytes(b"post\n")
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "b1", [
            journal.JournalEntry("post.jnl", _sha(b"post\n"), b"pre\n", _sha(b"pre\n"))])
        target.unlink()
        target.symlink_to(outside)
        reads: list[str] = []
        real_read_bytes = Path.read_bytes

        def recording_read_bytes(self: Path) -> bytes:
            reads.append(str(self))
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", recording_read_bytes)
        result = journal.undo_last(j, root, "post.jnl")
        assert result.error_code == "outside_active_root"
        assert str(outside) not in reads
        assert outside.read_bytes() == b"post\n"
    finally:
        journal.close_journal(j)


def test_recovery_refuses_parent_swapped_to_escaping_symlink(tmp_path: Path):
    root = tmp_path / "repo"
    target = _write(root, "sub/a.jnl", b"post\n")
    post = target.read_bytes()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "a.jnl"
    outside_file.write_bytes(post)
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "u1", [
            journal.JournalEntry("sub/a.jnl", _sha(post), b"pre\n", _sha(b"pre\n"))],
            committed=False)
    finally:
        journal.close_journal(j)
    _swap_parent_for_escaping_symlink(root, "sub", outside)
    summary = journal.recover_on_activate(
        journal.repo_journal_path(tmp_path / "store"), root
    )
    assert summary["recovered"] == 0 and summary["failed"] == 1
    assert outside_file.read_bytes() == post


def test_recover_on_activate_rolls_back_uncommitted_and_keeps_committed(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    rolled = _write(root, "rolled.jnl", b"old\n")
    rolled.write_bytes(b"new\n")
    created = _write(root, "created.jnl", b"created\n")
    unmatched = _write(root, "unmatched.jnl", b"unchanged\n")
    kept = _write(root, "kept.jnl", b"kept-post\n")
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "u1", [
            journal.JournalEntry("rolled.jnl", _sha(b"new\n"), b"old\n", _sha(b"old\n"))],
            committed=False)
        journal.record_batch(j, "u2", [
            journal.JournalEntry("created.jnl", _sha(b"created\n"))], committed=False)
        journal.record_batch(j, "c1", [
            journal.JournalEntry("unmatched.jnl", _sha(b"post\n"), b"unchanged\n",
                                 _sha(b"unchanged\n"))])
        journal.record_batch(j, "c2", [
            journal.JournalEntry("kept.jnl", _sha(b"kept-post\n"), b"kept-pre\n",
                                 _sha(b"kept-pre\n"))])
    finally:
        journal.close_journal(j)

    summary = journal.recover_on_activate(journal.repo_journal_path(tmp_path / "store"), root)
    assert summary["recovered"] == 2 and summary["failed"] == 0
    assert rolled.read_bytes() == b"old\n" and not created.exists()
    j = journal.open_journal(tmp_path / "store")
    try:
        assert journal.peek_last(j, root, "unmatched.jnl").error_code == "unknown_target"
        assert journal.peek_last(j, root, "kept.jnl").ok
    finally:
        journal.close_journal(j)

    missing = journal.recover_on_activate(tmp_path / "absent" / "store", root)
    assert missing == {"recovered": 0, "dropped": 0, "failed": 0, "reindexed": []}
    assert not (tmp_path / "absent").exists()


def test_recovery_keeps_preimage_when_disk_unknown(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    target = _write(root, "unknown.jnl", b"third\n")
    j = journal.open_journal(tmp_path / "store")
    try:
        journal.record_batch(j, "u1", [
            journal.JournalEntry("unknown.jnl", _sha(b"post\n"), b"pre\n", _sha(b"pre\n"))],
            committed=False)
    finally:
        journal.close_journal(j)
    summary = journal.recover_on_activate(journal.repo_journal_path(tmp_path / "store"), root)
    assert summary["unknown"] == 1
    assert target.read_bytes() == b"third\n"
    j = journal.open_journal(tmp_path / "store")
    try:
        pending = journal.pending_rows_for_paths(j, ["unknown.jnl"])
        assert pending and pending[0]["recovery_required"] == 1
    finally:
        journal.close_journal(j)


def test_path_layout_empty_duplicate_and_delete(tmp_path: Path):
    store_path = tmp_path / "store"
    assert journal.repo_journal_path(store_path) == tmp_path / "store.journal" / "journal.db"
    j = journal.open_journal(store_path)
    try:
        assert j.path == tmp_path / "store.journal" / "journal.db"
        with pytest.raises(journal.JournalError) as empty:
            journal.record_batch(j, "b0", [])
        assert empty.value.code == "empty_batch"
        root = tmp_path / "repo"
        root.mkdir()
        target = _write(root, "x.jnl", b"x\n")
        journal.record_batch(j, "b1", [
            journal.JournalEntry("x.jnl", _sha(target.read_bytes()))])
        with pytest.raises(journal.JournalError) as duplicate:
            journal.record_batch(j, "b1", [
                journal.JournalEntry("x.jnl", _sha(target.read_bytes()))])
        assert duplicate.value.code == "batch_conflict"
        assert journal.delete_batch(j, "b1") is True
        assert journal.peek_last(j, root, "x.jnl").error_code == "unknown_target"
        assert journal.delete_batch(j, "b1") is False
    finally:
        journal.close_journal(j)

def test_atomic_write_fsyncs_parent(tmp_path: Path, monkeypatch):
    """Both the legacy and contained atomic-write paths fsync the parent dir."""
    recorded: list[bool] = []
    real_fsync = os.fsync

    def recording(fd: int) -> None:
        recorded.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", recording)

    legacy = tmp_path / "legacy.txt"
    journal.atomic_write(legacy, b"one\n")
    assert legacy.read_bytes() == b"one\n"
    assert recorded.count(True) >= 1

    recorded.clear()
    (tmp_path / "sub").mkdir()
    contained = tmp_path / "sub" / "contained.txt"
    journal.atomic_write(contained, b"two\n", root=tmp_path)
    assert contained.read_bytes() == b"two\n"
    assert recorded.count(True) >= 1
