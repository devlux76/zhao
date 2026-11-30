"""Focused incremental/targeted regressions for v2 Slice 1B (#91).

Kept separate so the original oversized core test module does not grow past the
operator's line ratchet. Synthetic packs come from the main core test module.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence

import zhao.store as zhao_store

from zhao.indexer import index_paths, index_repo
from zhao.plugins import PackRegistry
from zhao.resolver import resolve_core
from zhao.sdk import (
    BODY_OK,
    CALL_REF_KIND,
    Analysis,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
)
from zhao.store import close_store, open_store
from tests.core.test_store_and_indexer import (
    ToyPack,
    _FakeBindings,
    _reg,
    _snapshot,
)


@dataclass
class MutableFuncScope:
    """Deliberately unhashable ordinary dataclass scope (__hash__ is None)."""

    start_byte: int
    end_byte: int
    names: frozenset[str] = frozenset()
    has_star: bool = False


class UnhashableScopePack(ToyPack):
    """Function-local import inside a pack-owned, non-frozen scope dataclass."""

    language_id = "scopelang"
    display_name = "ScopeLang"
    extensions = (".scope",)

    def extract(self, tree, source: bytes) -> Extraction:  # type: ignore[override]
        if getattr(tree, "path", "").endswith("dep.scope"):
            return Extraction(
                (ExtractedSymbol("helper", "function", 0, len(source), 0, len(source), BODY_OK),),
                (),
                (),
            )
        return Extraction(
            (ExtractedSymbol("run", "function", 0, len(source), 0, len(source), BODY_OK),),
            (ExtractedRef("helper", CALL_REF_KIND, 0, len(source), "run"),),
            (),
        )

    def analyze(self, tree) -> Analysis:  # type: ignore[override]
        n = len(tree.source)
        scope = MutableFuncScope(0, n)
        imp = ExtractedImport("dep", ("helper",), ("helper",), None)
        return Analysis(_FakeBindings({}, {}, (scope,), ()), ((0, n, imp),))

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        return (f"{module}.scope",)


def _clear_core_caches() -> None:
    with zhao_store._CACHE_LOCK:
        zhao_store._SOURCE_CACHE.clear()
        zhao_store._TREE_CACHE.clear()
        zhao_store._EXTRACT_CACHE.clear()
        zhao_store._ANALYSIS_CACHE.clear()


def _fresh_cold_snapshot(repo: Path, reg: PackRegistry) -> dict:
    fresh, _ = open_store(
        repo.parent / f"{repo.name}-fresh-state" / "db", pack_registry=reg
    )
    try:
        index_repo(repo, fresh, pack_registry=reg)
        return _snapshot(fresh)
    finally:
        close_store(fresh)


def test_index_paths_missing_module_materializes_imports_with_cold_cache(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "grow"
    repo.mkdir()
    (repo / "app.toy").write_bytes(b"import core: run\ndef go(): run()\n")
    (repo / "unrelated.toy").write_bytes(b"def stay():\n")
    reg = _reg(ToyPack())

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        index_repo(repo, store, pack_registry=reg)
        assert _snapshot(store)["uses"] == []

        # Add the previously missing module, then clear every core source tree
        # and analysis cache so only the affected file may be re-read.
        (repo / "core.toy").write_bytes(b"def run():\n")
        _clear_core_caches()

        real_read = Path.read_bytes

        def guarded_read(self: Path) -> bytes:
            assert self.name != "unrelated.toy", "cold index_paths read an unrelated file"
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", guarded_read)
        import builtins

        real_open = builtins.open

        def guarded_open(file, *args, **kwargs):
            assert not str(file).endswith("unrelated.toy"), (
                "cold index_paths opened an unrelated file"
            )
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", guarded_open)
        rep = index_paths(repo, store, ["core.toy"], pack_registry=reg)
        monkeypatch.undo()

        assert rep.indexed == 1
        snap = _snapshot(store)
        assert snap["imports"] == [["app.toy", "core.toy"]]
        assert snap["uses"] == [["app.toy", "run", "core.toy", "run"]]
        cold = _fresh_cold_snapshot(repo, reg)
        assert snap["imports"] == cold["imports"]
        assert snap["uses"] == cold["uses"]
    finally:
        close_store(store)


def test_index_paths_transitive_reexport_chain_matches_cold(tmp_path: Path):
    repo = tmp_path / "chain"
    repo.mkdir()
    (repo / "core.toy").write_bytes(b"def helper():\n")
    (repo / "barrel.toy").write_bytes(b"reexport core: helper\n")
    (repo / "app.toy").write_bytes(b"import barrel: helper\ndef go(): helper()\n")
    reg = _reg(ToyPack())

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        index_repo(repo, store, pack_registry=reg)
        expected = [["app.toy", "helper", "core.toy", "helper"]]
        assert _snapshot(store)["uses"] == expected

        # One-line shift moves core's symbol bytes; the two-hop re-export
        # chain must still resolve exactly like a fresh cold index.
        (repo / "core.toy").write_bytes(b"\ndef helper():\n")
        _clear_core_caches()
        index_paths(repo, store, ["core.toy"], pack_registry=reg)

        snap = _snapshot(store)
        assert snap["uses"] == expected
        assert snap == _fresh_cold_snapshot(repo, reg)
    finally:
        close_store(store)


def test_known_plus_unknown_import_candidates_refuse(tmp_path: Path):
    repo = tmp_path / "unknown"
    repo.mkdir()
    (repo / "core.toy").write_bytes(b"def helper():\n")
    (repo / "app.toy").write_bytes(
        b"import core: helper\nimport missing: helper\ndef go(): helper()\n"
    )
    reg = _reg(ToyPack())

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        rep = index_repo(repo, store, pack_registry=reg)
        assert rep.unresolved == 1
        assert _snapshot(store)["uses"] == []
    finally:
        close_store(store)


def test_function_local_import_with_unhashable_scope(tmp_path: Path):
    repo = tmp_path / "scopes"
    repo.mkdir()
    (repo / "caller.scope").write_bytes(b"call helper\n")
    (repo / "dep.scope").write_bytes(b"def helper\n")
    reg = _reg(UnhashableScopePack())

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        rep = index_repo(repo, store, pack_registry=reg)
        assert rep.unresolved == 0
        assert _snapshot(store)["uses"] == [
            ["caller.scope", "helper", "dep.scope", "helper"]
        ]
    finally:
        close_store(store)


def test_shared_bindings_visibility_cache_keeps_analyses_distinct():
    bindings = SimpleNamespace(
        module_defs={}, module_other={}, functions=(), classes=()
    )
    ref = ExtractedRef("t", CALL_REF_KIND, 0, 1, None)
    first = Analysis(bindings, ((0, 1, ExtractedImport("a", ("t",), ("t",), None)),))
    second = Analysis(bindings, ((0, 1, ExtractedImport("b", ("t",), ("t",), None)),))
    cache: dict = {}

    def mapper(module: str) -> str | None:
        return f"{module}.toy"

    def target_ids(file: str, name: str) -> Sequence[int]:
        return {"a.toy": [1], "b.toy": [2]}.get(file, [])

    assert resolve_core(ref, first, [], mapper, target_ids, cache) == 1
    assert resolve_core(ref, second, [], mapper, target_ids, cache) == 2


def test_membership_change_skips_unrelated_unresolved_and_resolved_importers(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "isolated"
    repo.mkdir()
    (repo / "dep.toy").write_bytes(b"def target():\n")
    (repo / "old_importer.toy").write_bytes(
        b"import dep: target\ndef go(): target()\n"
    )
    (repo / "orphan.toy").write_bytes(b"def run(): missing()\n")
    reg = _reg(ToyPack())
    db_path = tmp_path / "state" / "db"

    store, _ = open_store(db_path, pack_registry=reg)
    try:
        rep = index_repo(repo, store, pack_registry=reg)
        assert rep.unresolved == 1
        assert _snapshot(store)["uses"] == [
            ["old_importer.toy", "target", "dep.toy", "target"]
        ]
    finally:
        close_store(store)

    # Reopen from the persisted store (fresh-process analogue) and drop every
    # in-memory parse/analysis cache before adding one unrelated file.
    store, _ = open_store(db_path, pack_registry=reg)
    try:
        _clear_core_caches()
        (repo / "added.toy").write_bytes(b"def extra():\n")

        real_read = Path.read_bytes

        def guarded_read(self: Path) -> bytes:
            assert self.name not in {"old_importer.toy", "orphan.toy"}, (
                f"unrelated file read: {self.name}"
            )
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", guarded_read)
        import builtins

        real_open = builtins.open

        def guarded_open(file, *args, **kwargs):
            assert not str(file).endswith(("old_importer.toy", "orphan.toy")), (
                f"unrelated file opened: {file}"
            )
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", guarded_open)
        added = index_paths(repo, store, ["added.toy"], pack_registry=reg)
        monkeypatch.undo()

        assert added.indexed == 1
        assert _snapshot(store) == _fresh_cold_snapshot(repo, reg)
    finally:
        close_store(store)


def test_ambiguous_module_change_drops_stale_reexport_uses_targeted_and_warm(
    tmp_path: Path,
):
    repo = tmp_path / "ambig"
    repo.mkdir()
    (repo / "core.toy").write_bytes(b"def run():\n")
    (repo / "barrel.toy").write_bytes(b"reexport core: run\n")
    (repo / "app.toy").write_bytes(b"import barrel: run\ndef go(): run()\n")
    reg = _reg(ToyPack())

    targeted, _ = open_store(tmp_path / "targeted" / "db", pack_registry=reg)
    warm, _ = open_store(tmp_path / "warm" / "db", pack_registry=reg)
    try:
        index_repo(repo, targeted, pack_registry=reg)
        index_repo(repo, warm, pack_registry=reg)
        expected = [["app.toy", "run", "core.toy", "run"]]
        assert _snapshot(targeted)["uses"] == expected
        assert _snapshot(warm)["uses"] == expected

        # A second module "core" makes barrel's re-export hop ambiguous.
        (repo / "lib").mkdir()
        (repo / "lib" / "core.toy").write_bytes(b"def run():\n")
        _clear_core_caches()

        index_paths(repo, targeted, ["lib/core.toy"], pack_registry=reg)
        index_repo(repo, warm, pack_registry=reg)

        targeted_snap = _snapshot(targeted)
        warm_snap = _snapshot(warm)
        assert targeted_snap["uses"] == []
        assert warm_snap["uses"] == []
        cold = _fresh_cold_snapshot(repo, reg)
        assert targeted_snap == cold
        assert warm_snap == cold
    finally:
        close_store(targeted)
        close_store(warm)