"""Per-generation snapshots pair reader views with the warm caches they were opened against."""

from __future__ import annotations

import threading
from types import MappingProxyType

import pytest

from zhao import store
from tests.core.test_store_write_tx import _put


def _open(tmp_path):
    s, _ = store.open_store(tmp_path / "g")
    return s


def test_open_store_publishes_gen_1(tmp_path):
    s = _open(tmp_path)
    try:
        assert s.snapshot is not None
        # Opening publishes at least once (pack-stamp sync is its own write_tx since #199 phase 5).
        assert s.snapshot.gen >= 1
        assert s._gen == s.snapshot.gen
    finally:
        store.close_store(s)


def test_replace_file_bumps_gen_and_reader_sees_path(tmp_path):
    s = _open(tmp_path)
    try:
        gen_before = s.snapshot.gen
        _put(s, "a.toy", ["alpha"])
        assert s.snapshot.gen > gen_before
        with store.read_view(s):
            assert "a.toy" in store.file_map(s)
    finally:
        store.close_store(s)


def test_reader_stays_pinned_to_its_snapshot_across_commit(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["alpha"])
        reader_in = threading.Event()
        writer_done = threading.Event()
        results: dict = {}
        errors: list[BaseException] = []

        def reader():
            try:
                with store.read_view(s):
                    reader_in.set()
                    assert writer_done.wait(10)
                    results["file_map"] = "b.toy" in store.file_map(s)
                    results["rows"] = store.rows(
                        s,
                        "MATCH (f:File {path: $p}) RETURN f.path",
                        {"p": "b.toy"},
                    )
            except BaseException as exc:  # surfaced in the main thread
                errors.append(exc)
            finally:
                reader_in.set()

        t = threading.Thread(target=reader)
        t.start()
        try:
            assert reader_in.wait(10)
            _put(s, "b.toy", ["gamma"])
            writer_done.set()
        finally:
            t.join(10)
        assert not t.is_alive()
        assert not errors, errors
        assert results["file_map"] is False
        assert results["rows"] == []

        with store.read_view(s):
            assert "a.toy" in store.file_map(s)
            assert "b.toy" in store.file_map(s)
            assert store.rows(
                s, "MATCH (f:File {path: $p}) RETURN f.path", {"p": "b.toy"}
            ) == [["b.toy"]]
    finally:
        store.close_store(s)


def test_write_tx_that_raises_publishes_nothing(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["alpha"])
        before = s.snapshot
        gen = s._gen
        with pytest.raises(RuntimeError, match="boom"):
            with store.write_tx(s):
                _put(s, "c.toy", ["zeta"])
                raise RuntimeError("boom")
        assert s.snapshot is before
        assert s._gen == gen
        with store.read_view(s):
            assert "c.toy" not in store.file_map(s)
            assert "a.toy" in store.file_map(s)
    finally:
        store.close_store(s)


def test_maps_in_read_mode_are_read_only(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["alpha"])
        with store.read_view(s):
            maps = [
                store.file_map(s),
                store.file_meta_map(s),
                store.defs_map(s),
                store.name_path_map(s),
            ]
            for m in maps:
                assert isinstance(m, MappingProxyType)
            with pytest.raises(TypeError):
                maps[0]["x.toy"] = ("s", 0, 0)  # type: ignore[index]
            with pytest.raises(TypeError):
                maps[3]["alpha"] = []  # type: ignore[index]
    finally:
        store.close_store(s)


def test_lazy_name_path_map_fills_snapshot_not_working_cache(tmp_path):
    s = _open(tmp_path)
    try:
        _put(s, "a.toy", ["alpha"])
        store.reset_warm_maps(s)
        store.publish_snapshot(s)
        assert s._np_cache is None
        snap = s.snapshot
        assert snap is not None and snap.names is None
        with store.read_view(s):
            assert store.current_snapshot(s) is snap
            names = store.name_path_map(s)
            assert "alpha" in names
        assert s._np_cache is None
        assert snap.names is not None
        assert "alpha" in snap.names
    finally:
        store.close_store(s)
