"""Atomicity and visibility of incremental reindex transactions (#199 phase 2)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

import zhao.indexer as indexer_mod
from zhao.indexer import index_paths, index_repo
from zhao.store import close_store, current_conn, open_store, read_view
from tests.core.test_store_and_indexer import ToyPack, _reg


def _symbol_names(store) -> set[str]:
    with read_view(store):
        result = current_conn(store).execute("MATCH (s:Symbol) RETURN s.name_path")
        names: set[str] = set()
        while result.has_next():
            names.add(result.get_next()[0])
    return names


def test_index_paths_second_replace_failure_rolls_back_whole_reindex(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "atomic"
    repo.mkdir()
    (repo / "a.toy").write_bytes(b"def old_a():\n")
    (repo / "b.toy").write_bytes(b"def old_b():\n")
    reg = _reg(ToyPack())

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        index_repo(repo, store, pack_registry=reg)
        assert {"old_a", "old_b"} <= _symbol_names(store)

        (repo / "a.toy").write_bytes(b"def new_a():\n")
        (repo / "b.toy").write_bytes(b"def new_b():\n")

        real_replace = indexer_mod.replace_file
        calls: list[str] = []

        def failing_second(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 2:
                raise RuntimeError("boom on second file")
            return real_replace(*args, **kwargs)

        monkeypatch.setattr(indexer_mod, "replace_file", failing_second)
        with pytest.raises(RuntimeError, match="boom on second file"):
            index_paths(repo, store, ["a.toy", "b.toy"], pack_registry=reg)
        monkeypatch.undo()

        assert calls == ["a.toy", "b.toy"]
        names = _symbol_names(store)
        assert {"old_a", "old_b"} <= names
        assert not names & {"new_a", "new_b"}
        assert store._np_cache is None
        assert store._file_cache is None
        assert store._ref_cache is None
    finally:
        close_store(store)


def test_index_paths_writes_invisible_to_readers_until_commit(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "visible"
    repo.mkdir()
    (repo / "a.toy").write_bytes(b"def old_a():\n")
    (repo / "b.toy").write_bytes(b"def old_b():\n")
    reg = _reg(ToyPack())

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        index_repo(repo, store, pack_registry=reg)
        (repo / "a.toy").write_bytes(b"def new_a():\n")
        (repo / "b.toy").write_bytes(b"def new_b():\n")

        real_replace = indexer_mod.replace_file
        first_done = threading.Event()
        release = threading.Event()

        def pause_after_first(*args, **kwargs):
            out = real_replace(*args, **kwargs)
            if not first_done.is_set():
                first_done.set()
                assert release.wait(10), "main thread never released the writer"
            return out

        monkeypatch.setattr(indexer_mod, "replace_file", pause_after_first)
        errors: list[BaseException] = []

        def writer() -> None:
            try:
                index_paths(repo, store, ["a.toy", "b.toy"], pack_registry=reg)
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=writer)
        worker.start()
        try:
            assert first_done.wait(10), "writer never reached the first replace_file"
            mid = _symbol_names(store)
            assert {"old_a", "old_b"} <= mid
            assert not mid & {"new_a", "new_b"}
        finally:
            release.set()
            worker.join(20)
        monkeypatch.undo()

        assert not worker.is_alive()
        assert errors == []
        after = _symbol_names(store)
        assert {"new_a", "new_b"} <= after
        assert not after & {"old_a", "old_b"}
    finally:
        close_store(store)
