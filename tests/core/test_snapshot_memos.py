"""Resolver memos under a read view live on the snapshot, not on GraphStore."""

from __future__ import annotations

from pathlib import Path

from zhao.plugins import PackRegistry


def _reg(*packs) -> PackRegistry:
    return PackRegistry(packs={p.language_id: p for p in packs})


def test_read_view_resolution_uses_snapshot_memos(tmp_path: Path):
    from zhao import indexer, store
    from zhao.resolver import graph_mapped_module, resolve_ref
    from zhao.sdk import CALL_REF_KIND, ExtractedRef
    from tests.core.test_store_and_indexer import IndexedModPack, ToyPack

    toy, mod = ToyPack(), IndexedModPack()
    reg = _reg(toy, mod)
    repo = tmp_path / "repo"
    repo.mkdir()
    src = b"import core: run\ndef go(): run()\n"
    (repo / "app.toy").write_bytes(src)
    (repo / "core.toy").write_bytes(b"def run():\n")
    ref = ExtractedRef("run", CALL_REF_KIND, src.rindex(b"run"), src.rindex(b"run") + 3, "go")

    s, _ = store.open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        indexer.index_repo(repo, s, pack_registry=reg)
        # Warm the writer-side caches so identity and contents can be compared.
        s._vcache, s._map_memo, s._module_paths = {}, {}, {}
        outside_ref = resolve_ref(s, "app.toy", ref, reg)
        outside_map = graph_mapped_module(s, toy, "app.toy", "core")
        outside_mod = graph_mapped_module(s, mod, "app.toy", "core")
        assert outside_ref is not None and outside_map == "core.toy"
        before = (s._vcache, s._map_memo, s._module_paths)
        before_copy = (dict(s._vcache), dict(s._map_memo), dict(s._module_paths))
        snap = s.snapshot
        assert snap.memo == {}

        with store.read_view(s):
            assert store.current_snapshot(s) is snap
            assert resolve_ref(s, "app.toy", ref, reg) == outside_ref
            assert graph_mapped_module(s, toy, "app.toy", "core") == outside_map
            assert graph_mapped_module(s, mod, "app.toy", "core") == outside_mod

        assert (s._vcache, s._map_memo, s._module_paths) == before_copy
        assert s._vcache is before[0] and s._map_memo is before[1] and s._module_paths is before[2]
        assert {"vcache", "map_memo", "module_paths"} <= set(snap.memo)
        assert snap.memo["map_memo"]
    finally:
        store.close_store(s)


def test_index_repo_bumps_snapshot_gen_on_bulk_path(tmp_path: Path):
    from zhao import indexer, store
    from tests.core.test_store_and_indexer import ToyPack

    reg = _reg(ToyPack())
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.toy").write_bytes(b"def go():\n")
    s, _ = store.open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        gen_before = s.snapshot.gen
        indexer.index_repo(repo, s, pack_registry=reg)
        assert s.snapshot.gen > gen_before
        with store.read_view(s):
            assert "app.toy" in store.file_map(s)
    finally:
        store.close_store(s)
