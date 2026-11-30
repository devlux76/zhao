"""Red-first core tests for Slice 1B: store, 0-FP resolver, and indexer (#91).

Uses synthetic in-memory ``BaseLanguagePack`` implementations with non-language
extensions (``.toy``, ``.mod``) so zero external grammar wheels are required
and ``test_architecture_gates.py`` remains 100% language-neutral.
"""

from __future__ import annotations

import fcntl
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Sequence

import pytest

import zhao.store as zhao_store

from zhao.plugins import PackError, PackInfo, PackRegistry
from zhao.sdk import (
    BODY_OK,
    CALL_REF_KIND,
    DYNAMIC_REF_KIND,
    EXTERNAL_REF_KIND,
    Analysis,
    BaseLanguagePack,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
    select_unique_present,
)
from zhao.indexer import index_paths, index_repo, stale_files, walk_repo_stats
from zhao.store import (
    STORE_SCHEMA_VERSION,
    StoreLockedError,
    close_store,
    open_store,
    rows,
)


@dataclass(frozen=True)
class _FakeFuncScope:
    start_byte: int
    end_byte: int
    names: frozenset[str]
    has_star: bool = False


@dataclass(frozen=True)
class _FakeClassScope:
    start_byte: int
    end_byte: int
    name_path: str
    names: frozenset[str]


@dataclass(frozen=True)
class _FakeBindings:
    module_defs: dict[str, int]
    module_other: dict[str, int]
    functions: tuple[_FakeFuncScope, ...]
    classes: tuple[_FakeClassScope, ...]


class ToyPack(BaseLanguagePack):
    """Line-oriented synthetic language pack for ``.toy`` files.

    Mini-grammar (one construct per line):
      ``import <mod>: <src> [as <bound>]``
      ``reexport <mod>: <src>``
      ``let <name> = ...``          (module_other binding)
      ``class <C>: <attr1>,<attr2>`` (class header scope on that line)
      ``def <name>([<p1>,<p2>|*]): <call1>(); ext:<extcall>(); dyn:<dcall>()``
      ``call <name>()``             (module-level call)
    """

    language_id = "toy"
    display_name = "Toy"
    pack_version = "0.1.0"
    extensions = (".toy",)

    def __init__(
        self,
        *,
        extract_version: str = "1",
        resolution_version: str = "1",
        allow_reexports: bool = True,
    ) -> None:
        self.extract_version = extract_version
        self.resolution_version = resolution_version
        self.allow_reexports = allow_reexports

    def parse(self, path: str, source: bytes):  # type: ignore[override]
        return SimpleNamespace(path=path, source=source)

    def extract(self, tree, source: bytes) -> Extraction:  # type: ignore[override]
        symbols: list[ExtractedSymbol] = []
        refs: list[ExtractedRef] = []
        imports: list[ExtractedImport] = []
        offset = 0
        for raw_line in source.splitlines(keepends=True):
            line = raw_line.decode("utf-8", "replace").strip()
            end_line = offset + len(raw_line)
            if line.startswith(("import ", "reexport ")):
                is_re = line.startswith("reexport ")
                rest = line.split(" ", 1)[1]
                mod, spec = [p.strip() for p in rest.split(":", 1)]
                if " as " in spec:
                    src_name, bound = [p.strip() for p in spec.split(" as ", 1)]
                else:
                    src_name = bound = spec
                if not is_re or self.allow_reexports:
                    imports.append(ExtractedImport(mod, (bound,), (src_name,), None))
            elif line.startswith("class "):
                rest = line[len("class ") :]
                cname, body = [p.strip() for p in rest.split(":", 1)]
                bstart = offset + raw_line.find(b":") + 1
                symbols.append(
                    ExtractedSymbol(cname, "class", offset, end_line, bstart, end_line, BODY_OK)
                )
                for item in [x.strip() for x in body.split(";") if x.strip()]:
                    if item.endswith("()"):
                        tname = item[:-2].strip()
                        refs.append(
                            ExtractedRef(tname, CALL_REF_KIND, bstart, end_line - 1, cname)
                        )
            elif line.startswith("def "):
                rest = line[len("def ") :]
                head, body = [p.strip() for p in rest.split(":", 1)]
                fname = head[: head.index("(")].strip()
                bstart = offset + raw_line.find(b":") + 1
                sig = f"def {head}" if self.extract_version == "1" else f"fn {head}"
                symbols.append(
                    ExtractedSymbol(
                        fname, "function", offset, end_line, bstart, end_line, BODY_OK, signature=sig
                    )
                )
                cpos = bstart
                for item in [x.strip() for x in body.split(";") if x.strip()]:
                    if item.endswith("()"):
                        raw_t = item[:-2].strip()
                        if raw_t.startswith("ext:"):
                            kind, tname = EXTERNAL_REF_KIND, raw_t[4:]
                        elif raw_t.startswith("dyn:"):
                            kind, tname = DYNAMIC_REF_KIND, raw_t[4:]
                        else:
                            kind, tname = CALL_REF_KIND, raw_t
                        refs.append(ExtractedRef(tname, kind, cpos, cpos + len(tname), fname))
                    cpos += len(item) + 1
            elif line.startswith("call ") and line.endswith("()"):
                tname = line[len("call ") : -2].strip()
                refs.append(ExtractedRef(tname, CALL_REF_KIND, offset, end_line - 1, None))
            offset = end_line
        return Extraction(tuple(symbols), tuple(refs), tuple(imports))

    def analyze(self, tree) -> Analysis:  # type: ignore[override]
        source: bytes = tree.source
        mod_defs: dict[str, int] = {}
        mod_other: dict[str, int] = {}
        funcs: list[_FakeFuncScope] = []
        classes: list[_FakeClassScope] = []
        import_sites: list[tuple[int, int, ExtractedImport]] = []
        reexports: list[ExtractedImport] = []
        offset = 0
        for raw_line in source.splitlines(keepends=True):
            line = raw_line.decode("utf-8", "replace").strip()
            end_line = offset + len(raw_line)
            if line.startswith(("import ", "reexport ")):
                is_re = line.startswith("reexport ")
                rest = line.split(" ", 1)[1]
                mod, spec = [p.strip() for p in rest.split(":", 1)]
                if " as " in spec:
                    src_name, bound = [p.strip() for p in spec.split(" as ", 1)]
                else:
                    src_name = bound = spec
                imp = ExtractedImport(mod, (bound,), (src_name,), None)
                import_sites.append((offset, end_line, imp))
                if is_re:
                    reexports.append(imp)
            elif line.startswith("let "):
                vname = line[len("let ") :].split("=", 1)[0].strip()
                mod_other[vname] = mod_other.get(vname, 0) + 1
            elif line.startswith("class "):
                rest = line[len("class ") :]
                cname, body = [p.strip() for p in rest.split(":", 1)]
                mod_defs[cname] = mod_defs.get(cname, 0) + 1
                attrs = frozenset(
                    x.strip()
                    for part in body.split(";")
                    for x in part.split(",")
                    if x.strip() and not x.strip().endswith("()")
                )
                classes.append(_FakeClassScope(offset, end_line, cname, attrs))
            elif line.startswith("def "):
                rest = line[len("def ") :]
                head, _body = [p.strip() for p in rest.split(":", 1)]
                fname = head[: head.index("(")].strip()
                params_raw = head[head.index("(") + 1 : head.index(")")].strip()
                mod_defs[fname] = mod_defs.get(fname, 0) + 1
                has_star = params_raw == "*"
                pnames = (
                    frozenset()
                    if has_star or not params_raw
                    else frozenset(p.strip() for p in params_raw.split(",") if p.strip())
                )
                funcs.append(_FakeFuncScope(offset, end_line, pnames, has_star=has_star))
            offset = end_line
        return Analysis(
            _FakeBindings(mod_defs, mod_other, tuple(funcs), tuple(classes)),
            tuple(import_sites),
            exports=tuple(reexports),
        )

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        rel = module.replace(".", "/")
        return (f"{rel}.toy", f"lib/{rel}.toy")

    def target_ids(
        self,
        file: str,
        name: str,
        plain_ids: Callable[[str, str], Sequence[int]],
        analysis_for: Callable[[str], Analysis | None],
        hop_mapper: Callable[[str], str | None],
    ) -> Sequence[int]:
        direct = plain_ids(file, name)
        if direct or not self.allow_reexports:
            return direct
        analysis = analysis_for(file)
        if analysis is None or not analysis.exports:
            return ()
        hops = [imp for imp in analysis.exports if name in imp.names]
        if len(hops) != 1:
            return ()
        imp = hops[0]
        idx = imp.names.index(name)
        src = imp.source_names[idx]
        target = hop_mapper(imp.module)
        return plain_ids(target, src) if target is not None else ()

    def definition_name_range(self, tree, byte: int):  # type: ignore[override]
        return None

    def reference_name_node(self, node):  # type: ignore[override]
        return None


class IndexedModPack(ToyPack):
    """Synthetic pack opting into ``uses_indexed_modules = True`` (``.mod``)."""

    language_id = "modlang"
    display_name = "ModLang"
    extensions = (".mod",)
    uses_indexed_modules = True

    def extract(self, tree, source: bytes) -> Extraction:  # type: ignore[override]
        base = super().extract(tree, source)
        symbols = list(base.symbols)
        offset = 0
        for raw_line in source.splitlines(keepends=True):
            line = raw_line.decode("utf-8", "replace").strip()
            end_line = offset + len(raw_line)
            if line.startswith("module "):
                mname = line[len("module ") :].strip()
                symbols.insert(
                    0, ExtractedSymbol(mname, "module", offset, end_line, offset, end_line, BODY_OK)
                )
            offset = end_line
        return Extraction(tuple(symbols), base.refs, base.imports)

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        return ()  # resolved strictly via indexed module symbols


def _reg(*packs: BaseLanguagePack, errors: Sequence[PackError] = ()) -> PackRegistry:
    mapping = {p.language_id: p for p in packs}
    infos = {
        p.language_id: PackInfo(p.language_id, p.display_name, p.pack_version, p.extensions)
        for p in packs
    }
    return PackRegistry(mapping, errors, infos=infos)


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


def _snapshot(store) -> dict:
    return {
        "files": rows(store, "MATCH (f:File) RETURN f.path, f.lang, f.sha256, f.size ORDER BY f.path"),
        "symbols": rows(
            store,
            "MATCH (s:Symbol) RETURN s.file, s.name_path, s.kind, s.start_byte, s.end_byte, "
            "s.body_start, s.body_end, s.sig_hash, s.body_status, s.signature "
            "ORDER BY s.file, s.start_byte, s.name_path",
        ),
        "refs": rows(
            store,
            "MATCH (r:Ref) RETURN r.file, r.target_name, r.kind, r.start_byte, r.end_byte, r.resolved "
            "ORDER BY r.file, r.start_byte, r.target_name",
        ),
        "defines": rows(
            store,
            "MATCH (f:File)-[:DEFINES]->(s:Symbol) RETURN f.path, s.name_path ORDER BY f.path, s.name_path",
        ),
        "uses": rows(
            store,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.file, r.target_name, s.file, s.name_path "
            "ORDER BY r.file, r.start_byte, s.file, s.name_path",
        ),
        "in_symbol": rows(
            store,
            "MATCH (r:Ref)-[:IN_SYMBOL]->(s:Symbol) RETURN r.file, r.target_name, s.name_path "
            "ORDER BY r.file, r.start_byte, s.name_path",
        ),
        "imports": rows(
            store,
            "MATCH (a:File)-[:IMPORTS]->(b:File) RETURN a.path, b.path ORDER BY a.path, b.path",
        ),
    }


def test_zero_pack_index_and_walk(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.toy").write_bytes(b"def f(): pass\n")
    (repo / "README.md").write_bytes(b"# readme\n")
    empty = _reg()

    assert walk_repo_stats(repo, empty) == []
    store, rebuilt = open_store(tmp_path / "state" / "db", pack_registry=empty)
    try:
        assert rebuilt is None
        report = index_repo(repo, store, pack_registry=empty)
        assert (report.indexed, report.skipped, report.removed, report.symbols, report.refs) == (
            0, 0, 0, 0, 0,
        )
        assert stale_files(repo, store, pack_registry=empty) == []
    finally:
        close_store(store)


def test_git_walk_includes_tracked_and_untracked_and_skips_gitignored(tmp_path: Path):
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".gitignore").write_text("ignored.toy\nbuild/\n", encoding="utf-8")
    (repo / "tracked.toy").write_bytes(b"def t():\n")
    subprocess.run(["git", "add", ".gitignore", "tracked.toy"], cwd=repo, check=True)
    # Untracked non-ignored file (#54) must be discovered without git add!
    (repo / "untracked.toy").write_bytes(b"import tracked: t\ndef u(): t()\n")
    (repo / "ignored.toy").write_bytes(b"def ig():\n")
    (repo / "build").mkdir()
    (repo / "build" / "gen.toy").write_bytes(b"def gen():\n")

    reg = _reg(ToyPack())
    walked = [rel for rel, _, _ in walk_repo_stats(repo, reg)]
    assert walked == ["tracked.toy", "untracked.toy"]

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        rep = index_repo(repo, store, pack_registry=reg)
        assert rep.indexed == 2
        assert rep.unresolved == 0
        assert _snapshot(store)["uses"] == [["untracked.toy", "t", "tracked.toy", "t"]]
    finally:
        close_store(store)


def test_cold_bulk_equals_incremental_and_zero_fp_rules(tmp_path: Path):
    files = {
        "core.toy": b"def helper(x):\ndef unused():\n",
        " facade.toy".strip(): b"reexport core: helper\n",
        "app.toy": (
            b"import facade: helper as h\n"
            b"def ok(): h(); ext:Println(); dyn:method()\n"
            b"def shadowed(h): h()\n"
            b"def starred(*): h()\n"
        ),
        "cls.toy": (
            b"import core: helper\n"
            b"class Box: helper; helper()\n"
        ),
        "ambig_a.toy": b"def twin():\n",
        "lib/ambig_a.toy": b"def twin():\n",
        "ambig_caller.toy": b"import ambig_a: twin\ndef c(): twin()\n",
    }
    reg = _reg(ToyPack())

    cold_repo = tmp_path / "cold"
    cold_repo.mkdir()
    for rel, data in files.items():
        p = cold_repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    warm_repo = tmp_path / "warm"
    warm_repo.mkdir()
    first_key = "core.toy"
    (warm_repo / first_key).write_bytes(files[first_key])

    cold_store, _ = open_store(tmp_path / "s_cold" / "db", pack_registry=reg)
    warm_store, _ = open_store(tmp_path / "s_warm" / "db", pack_registry=reg)
    try:
        cold_rep = index_repo(cold_repo, cold_store, pack_registry=reg)
        # Seed warm store with 1 file, then add the rest so _index_per_file runs.
        index_repo(warm_repo, warm_store, pack_registry=reg)
        for rel, data in files.items():
            p = warm_repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        index_repo(warm_repo, warm_store, pack_registry=reg)

        snap = _snapshot(cold_store)
        assert snap == _snapshot(warm_store)
        # Only `ok` -> `core.toy:helper` resolves! Shadowed, starred, class-body
        # shadow, ambiguous 2-candidate module, external, and dynamic stay out of USES.
        assert snap["uses"] == [["app.toy", "h", "core.toy", "helper"]]
        # External unresolved does NOT count in IndexReport.unresolved:
        # Unresolved = dyn:method (1) + shadowed h (1) + starred h (1) + cls helper (1) + ambig twin (1) = 5
        assert cold_rep.unresolved == 5
    finally:
        close_store(cold_store)
        close_store(warm_store)


def test_indexed_modules_and_targeted_index_paths(tmp_path: Path, monkeypatch):
    repo = tmp_path / "mods"
    repo.mkdir()
    (repo / "custom_loc.mod").write_bytes(b"module Alpha.Beta\ndef run():\n")
    (repo / "caller.mod").write_bytes(b"import Alpha.Beta: run\ndef entry(): run()\n")
    (repo / "untouched.mod").write_bytes(b"module Untouched\ndef stay():\n")

    reg = _reg(IndexedModPack())
    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        rep = index_repo(repo, store, pack_registry=reg)
        assert rep.unresolved == 0
        assert _snapshot(store)["uses"] == [["caller.mod", "run", "custom_loc.mod", "run"]]

        # Mutate custom_loc.mod and run targeted index_paths: untouched.mod on
        # disk must NOT be read/hashed!
        (repo / "custom_loc.mod").write_bytes(b"module Alpha.Beta\ndef renamed():\n")
        real_read = Path.read_bytes

        def guarded_read(self: Path) -> bytes:
            assert self.name != "untouched.mod", "targeted index_paths read untouched file!"
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", guarded_read)
        # Also guard builtins.open against reading untouched.mod
        import builtins
        real_open = builtins.open

        def guarded_open(file, *args, **kwargs):
            assert not str(file).endswith("untouched.mod"), "targeted index_paths opened untouched!"
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", guarded_open)

        t_rep = index_paths(repo, store, ["custom_loc.mod"], pack_registry=reg)
        assert t_rep.indexed == 1
        # caller.mod's call to `run` is now unresolved!
        assert _snapshot(store)["uses"] == []

        # Restore monkeypatches and verify cold-index equivalence + deletion via index_paths
        monkeypatch.undo()
        (repo / "custom_loc.mod").unlink()
        rem_rep = index_paths(repo, store, ["custom_loc.mod"], pack_registry=reg)
        assert rem_rep.removed == 1
        assert [r[0] for r in _snapshot(store)["files"]] == ["caller.mod", "untouched.mod"]
    finally:
        close_store(store)


def test_per_pack_extract_and_resolution_stamps(tmp_path: Path):
    repo = tmp_path / "stamps"
    repo.mkdir()
    (repo / "core.toy").write_bytes(b"def helper():\n")
    (repo / "mid.toy").write_bytes(b"reexport core: helper\n")
    (repo / "use.toy").write_bytes(b"import mid: helper\ndef go(): helper()\n")
    (repo / "other.mod").write_bytes(b"module M\ndef m():\n")

    reg_v1 = _reg(
        ToyPack(extract_version="1", resolution_version="1", allow_reexports=False),
        IndexedModPack(extract_version="1", resolution_version="1"),
    )
    db_path = tmp_path / "state" / "db"
    store, _ = open_store(db_path, pack_registry=reg_v1)
    index_repo(repo, store, pack_registry=reg_v1)
    assert _snapshot(store)["uses"] == []  # reexports disabled in v1
    close_store(store)

    # 1. Warm reopen with identical versions -> 0 indexed, 4 skipped
    store, _ = open_store(db_path, pack_registry=reg_v1)
    noop = index_repo(repo, store, pack_registry=reg_v1)
    assert (noop.indexed, noop.skipped) == (0, 4)
    close_store(store)

    # 2. Bump ONLY resolution_version on ToyPack (enabling re-export target_ids;
    #    note `reexport` import was omitted when allow_reexports=False, so test
    #    resolution_version on target_ids directly using direct import first, or
    #    bump extract_version="2" for ToyPack while ModPack stays "1"):
    reg_ext2 = _reg(
        ToyPack(extract_version="2", resolution_version="1", allow_reexports=True),
        IndexedModPack(extract_version="1", resolution_version="1"),
    )
    store, _ = open_store(db_path, pack_registry=reg_ext2)
    ext_rep = index_repo(repo, store, pack_registry=reg_ext2)
    # Only the 3 .toy files re-extract; other.mod is skipped!
    assert (ext_rep.indexed, ext_rep.skipped) == (3, 1)
    assert any(r[9] == "fn helper()" for r in _snapshot(store)["symbols"] if r[0] == "core.toy")
    close_store(store)

    # 3. Now disable reexports in target_ids ONLY (keeping stored Extraction
    #    unchanged) by subclassing target_ids, and bump resolution_version="2":
    class NoHopToyPack(ToyPack):
        def target_ids(self, file, name, plain_ids, analysis_for, hop_mapper):
            return plain_ids(file, name)

    reg_res2 = _reg(
        NoHopToyPack(extract_version="2", resolution_version="2", allow_reexports=True),
        IndexedModPack(extract_version="1", resolution_version="1"),
    )
    store, _ = open_store(db_path, pack_registry=reg_res2)
    res_rep = index_repo(repo, store, pack_registry=reg_res2)
    # 0 files re-extracted (all 4 skipped), yet stored Toy refs re-resolved!
    assert (res_rep.indexed, res_rep.skipped) == (0, 4)
    assert _snapshot(store)["uses"] == []
    # Subsequent warm run does not re-scan:
    res_noop = index_repo(repo, store, pack_registry=reg_res2)
    assert (res_noop.indexed, res_noop.skipped) == (0, 4)
    close_store(store)


def test_store_schema_mismatch_and_corrupt_rebuild_preserve_journal(tmp_path: Path):
    db_path = tmp_path / "state" / "db"
    journal_path = tmp_path / "state" / "db.journal.sqlite3"
    reg = _reg(ToyPack())

    # Create a store and tamper its schema version to "1"
    store, rebuilt = open_store(db_path, pack_registry=reg)
    assert rebuilt is None
    journal_bytes = b"preserved-sqlite-journal-payload"
    journal_path.write_bytes(journal_bytes)
    store.conn.execute(
        "MATCH (m:Meta {k: 'store_schema_version'}) SET m.v = '1'"
    )
    close_store(store)

    reopened, rebuilt = open_store(db_path, pack_registry=reg)
    try:
        assert rebuilt is not None
        assert rebuilt["reason"] == "schema_version_mismatch"
        assert journal_path.read_bytes() == journal_bytes
        ver = rows(reopened, "MATCH (m:Meta {k: 'store_schema_version'}) RETURN m.v")
        assert ver == [[STORE_SCHEMA_VERSION]]
    finally:
        close_store(reopened)

    # Corrupt bytes at db_path -> quarantined & rebuilt, journal untouched
    db_path.write_bytes(b"not-a-valid-ladybug-database\x00\xff")
    recovered, rebuilt2 = open_store(db_path, pack_registry=reg)
    try:
        assert rebuilt2 is not None
        assert journal_path.read_bytes() == journal_bytes
    finally:
        close_store(recovered)


def test_store_lock_timeout_carries_diagnostic_detail(tmp_path: Path):
    db_path = tmp_path / "locked" / "db"
    lock_path = db_path.with_name(db_path.name + ".recovery.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(StoreLockedError) as exc_info:
            open_store(db_path, lock_budget_s=0.08)
        err = exc_info.value
        assert str(lock_path) in str(err)
        assert err.budget_s == pytest.approx(0.08)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def test_non_git_walk_excludes_artifacts_symlinks_and_detects_stale_files(tmp_path: Path):
    outside = tmp_path / "outside.toy"
    outside.write_bytes(b"def leaked():\n")

    repo = tmp_path / "plain_repo"
    repo.mkdir()
    (repo / "keep.toy").write_bytes(b"def k():\n")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "dep.toy").write_bytes(b"def d():\n")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "v.toy").write_bytes(b"def v():\n")
    (repo / "escape.toy").symlink_to(outside)

    reg = _reg(ToyPack())
    assert [r for r, _, _ in walk_repo_stats(repo, reg)] == ["keep.toy"]

    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        index_repo(repo, store, pack_registry=reg)
        assert stale_files(repo, store, pack_registry=reg) == []
        (repo / "keep.toy").write_bytes(b"def k_mod():\n")
        (repo / "added.toy").write_bytes(b"def added():\n")
        assert stale_files(repo, store, pack_registry=reg) == ["added.toy", "keep.toy"]
    finally:
        close_store(store)


def test_ambiguous_indexed_modules_refused_zero_fp(tmp_path: Path):
    repo = tmp_path / "dupmods"
    repo.mkdir()
    (repo / "one.mod").write_bytes(b"module Shared\ndef run():\n")
    (repo / "two.mod").write_bytes(b"module Shared\ndef run():\n")
    (repo / "caller.mod").write_bytes(b"import Shared: run\ndef entry(): run()\n")

    reg = _reg(IndexedModPack())
    store, _ = open_store(tmp_path / "state" / "db", pack_registry=reg)
    try:
        rep = index_repo(repo, store, pack_registry=reg)
        assert rep.unresolved == 1
        assert _snapshot(store)["uses"] == []
    finally:
        close_store(store)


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
