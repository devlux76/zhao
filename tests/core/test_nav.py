"""Navigation, activation, containment and refusal contracts (v2 Slice 1C)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Sequence

import pytest

from zhao import journal, nav, store
from zhao.plugins import PackError, PackInfo, PackRegistry
from zhao.sdk import (
    CALL_REF_KIND,
    DYNAMIC_REF_KIND,
    EXTERNAL_REF_KIND,
    Analysis,
    BaseLanguagePack,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
)


class DemoPack(BaseLanguagePack):
    """Line-oriented synthetic pack (``.demo``); no grammar wheel required."""

    language_id = "demo"
    display_name = "Demo"
    extensions = (".demo",)

    def parse(self, path: str, source: bytes):
        headers: dict[str, int] = {}
        offset = 0
        for raw in source.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("def ") and "(" in line and ":" in line:
                name = line[4 : line.index("(")].strip()
                headers[name] = offset + raw.index(b":") + 1
            offset += len(raw)
        root = None
        if b"!ERROR" in source:
            root = SimpleNamespace(type="ERROR", is_missing=False,
                                   start_byte=0, end_byte=1, children=[])
        return SimpleNamespace(path=path, source=source, root_node=root, headers=headers)

    def extract(self, tree, source: bytes) -> Extraction:
        symbols: list[ExtractedSymbol] = []
        refs: list[ExtractedRef] = []
        imports: list[ExtractedImport] = []
        offset = 0
        for raw in source.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace").strip()
            end = offset + len(raw)
            if line.startswith("import "):
                mod, spec = [part.strip() for part in line[7:].split(":", 1)]
                if " as " in spec:
                    src, bound = [part.strip() for part in spec.split(" as ", 1)]
                else:
                    src = bound = spec
                imports.append(ExtractedImport(mod, (bound,), (src,), None))
            elif line.startswith("def ") and ":" in line:
                header, body = line[4:].split(":", 1)
                name = header[: header.index("(")].strip()
                body_start = offset + raw.index(b":") + 1
                symbols.append(ExtractedSymbol(name, "function", offset, end,
                                               body_start, end))
                name_start = offset + raw.index(name.encode())
                refs.append(ExtractedRef(name, CALL_REF_KIND,
                                         name_start, name_start + len(name), name))
                cursor = body_start
                for token in [part.strip() for part in body.split(",") if part.strip()]:
                    target = token.split(":", 1)[1] if ":" in token else token
                    kind = (EXTERNAL_REF_KIND if token.startswith("ext:") else
                            DYNAMIC_REF_KIND if token.startswith("dyn:") else
                            CALL_REF_KIND)
                    start = cursor + body.find(token, cursor - body_start)
                    refs.append(ExtractedRef(target, kind, start,
                                             start + len(target), name))
                    cursor = start + len(token)
            offset = end
        return Extraction(tuple(symbols), tuple(refs), tuple(imports))

    def analyze(self, tree) -> Analysis:
        imports = []
        offset = 0
        for raw in tree.source.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("import "):
                mod, spec = [part.strip() for part in line[7:].split(":", 1)]
                if " as " in spec:
                    src, bound = [part.strip() for part in spec.split(" as ", 1)]
                else:
                    src = bound = spec
                imports.append((offset, offset + len(raw),
                                ExtractedImport(mod, (bound,), (src,), None)))
            offset += len(raw)
        bindings = SimpleNamespace(module_defs={}, module_other={},
                                   functions=(), classes=())
        return Analysis(bindings, tuple(imports))

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        rel = module.replace(".", "/")
        return (f"{rel}.demo", f"lib/{rel}.demo")

    def definition_name_range(self, tree, byte: int):
        return None

    def reference_name_node(self, node):
        return None

    def is_declaration_head(self, tree, start: int, end: int, name_path: str) -> bool:
        return end <= tree.headers.get(name_path, -1)

    def display_target_name(self, target_name: str) -> str:
        return target_name.replace("__", ".")

    def has_global_symbol_name(self, name_path: str) -> bool:
        return False


class GlobalDemoPack(DemoPack):
    def has_global_symbol_name(self, name_path: str) -> bool:
        return True


def _reg(*packs: BaseLanguagePack, errors: Sequence[PackError] = ()) -> PackRegistry:
    infos = {p.language_id: PackInfo(p.language_id, p.display_name,
                                     p.pack_version, p.extensions) for p in packs}
    return PackRegistry({p.language_id: p for p in packs}, errors, infos=infos)


def _write(root: Path, files: dict[str, bytes | str]) -> dict[str, Path]:
    written: dict[str, Path] = {}
    for rel, data in files.items():
        target = written[rel] = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode() if isinstance(data, str) else data)
    return written


def _activate(tmp_path: Path, reg: PackRegistry, files: dict[str, Any],
              name: str = "repo", state: str = "state") -> nav.Repo:
    root = tmp_path / name
    root.mkdir(parents=True)
    _write(root, files)
    return nav.activate_repo(root, state_dir=tmp_path / state, pack_registry=reg)


def test_zero_pack_status_and_unsupported_language(tmp_path: Path):
    empty = _reg()
    repo = _activate(tmp_path, empty, {"app.demo": "def f():\n", "README.md": "x\n"})
    try:
        result = nav.status(repo, registry=empty)
        assert result["files"] == result["symbols"] == result["refs"] == 0
        assert result["unresolved"] == result["external"] == 0
        assert result["packs"] == [] and result["pack_errors"] == []
        for call in (lambda: nav.outline(repo, "app.demo", pack_registry=empty),
                     lambda: nav.inspect(repo, "app.demo", "f", pack_registry=empty),
                     lambda: nav.diagnostics(repo, "app.demo", pack_registry=empty)):
            with pytest.raises(nav.NavError) as refused:
                call()
            assert refused.value.code == "unsupported_language"
            assert refused.value.extra["suffix"] == ".demo"
            assert ".demo" in refused.value.message
    finally:
        repo.close()


def test_activation_canonicalizes_and_uses_state_env(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _write(root, {"a.demo": "def a():\n"})
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    reg = _reg(DemoPack())
    repo = nav.activate_repo(link, state_dir=tmp_path / "state", pack_registry=reg)
    try:
        leaf = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
        assert repo.root == root.resolve()
        assert repo.store_path == tmp_path / "state" / "repos" / leaf
        assert repo.journal_path == repo.store_path.with_name(leaf + ".journal") / "journal.db"
        assert repo.index is not None and repo.index.indexed == 1
    finally:
        repo.close()

    env_state = tmp_path / "env-state"
    monkeypatch.setenv(nav.STATE_DIR_ENV, str(env_state))
    repo = nav.activate_repo(root, pack_registry=reg)
    try:
        assert repo.store_path.parent == env_state / "repos"
    finally:
        repo.close()


def test_paths_outside_active_root_refuse_before_reading(tmp_path: Path, monkeypatch):
    outside = tmp_path / "outside.demo"
    outside.write_text("def stolen():\n", encoding="utf-8")
    reg = _reg(DemoPack())
    repo = _activate(tmp_path, reg, {"a.demo": "def a():\n"})
    real_read = Path.read_bytes

    def guarded(self: Path) -> bytes:
        assert self.resolve().is_relative_to(repo.root), f"read outside root: {self}"
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", guarded)
    try:
        for escape in ("../outside.demo", str(outside)):
            with pytest.raises(nav.NavError) as refused:
                nav.outline(repo, escape, pack_registry=reg)
            assert refused.value.code == "outside_active_root"
    finally:
        repo.close()


def test_outline_signatures_and_inspect_slices(tmp_path: Path):
    long_name = "def long(" + ", ".join(f"p{i}" for i in range(90)) + "):\n"
    text = "def alpha(a, b): call:beta\n" + "def beta():\n" + long_name
    reg = _reg(DemoPack())
    repo = _activate(tmp_path, reg, {"a.demo": text})
    try:
        result = nav.outline(repo, "a.demo", pack_registry=reg)
        assert result["revision"] == hashlib.sha256(text.encode()).hexdigest()
        assert [s["name_path"] for s in result["symbols"]] == ["alpha", "beta", "long"]
        assert result["symbols"][0]["signature"] == "def alpha(a, b):"
        assert len(result["symbols"][2]["signature"]) <= 240
        inspected = nav.inspect(repo, "a.demo", "alpha", pack_registry=reg)
        assert inspected["revision"] == result["revision"]
        assert inspected["signature"] == "def alpha(a, b):"
        assert inspected["source"] == "def alpha(a, b): call:beta\n"
        assert inspected["body"] == " call:beta\n"
        stripped = nav.inspect(repo, "a.demo", "alpha", include_source=False,
                               include_body=False, pack_registry=reg)
        assert "source" not in stripped and "body" not in stripped
        with pytest.raises(nav.NavError) as refused:
            nav.inspect(repo, "a.demo", pack_registry=reg)
        assert refused.value.code == "ambiguous_target"
    finally:
        repo.close()


def test_stale_unindexed_and_missing_file_refusals(tmp_path: Path):
    reg = _reg(DemoPack())
    repo = _activate(tmp_path, reg, {"a.demo": "def a():\n"})
    try:
        (repo.root / "a.demo").write_text("def a(): call:b\n", encoding="utf-8")
        with pytest.raises(nav.NavError) as stale:
            nav.outline(repo, "a.demo", pack_registry=reg)
        assert stale.value.code == "stale_revision"
        _write(repo.root, {"new.demo": "def n():\n"})
        with pytest.raises(nav.NavError) as unindexed:
            nav.outline(repo, "new.demo", pack_registry=reg)
        assert unindexed.value.code == "unindexed_file"
        (repo.root / "a.demo").unlink()
        with pytest.raises(nav.NavError) as missing:
            nav.outline(repo, "a.demo", pack_registry=reg)
        assert missing.value.code == "missing_file"
    finally:
        repo.close()


def test_where_uses_impact_search_and_status(tmp_path: Path):
    reg = _reg(DemoPack())
    repo = _activate(tmp_path, reg, {
        "lib.demo": "def target():\n",
        "other.demo": "import lib: target\ndef run(): call:target\n",
        "local.demo": "def target():\n",
    })
    try:
        found = nav.where(repo, "target", pack_registry=reg)
        assert [hit["file"] for hit in found] == ["lib.demo", "local.demo"]
        calls = nav.uses(repo, "target", pack_registry=reg)
        assert [(hit["file"], hit["in_symbol"]) for hit in calls] == [("other.demo", "run")]
        layers = nav.impact(repo, "target", depth=2, pack_registry=reg)
        assert layers and "run" in layers[0]
        hits = nav.search(repo, "target", pack_registry=reg)
        assert any(hit["name_path"] == "target" for hit in hits)
        result = nav.status(repo, pack_registry=reg)
        assert (result["files"], result["symbols"], result["refs"]) == (3, 3, 4)
        assert result["unresolved"] == result["external"] == 0
    finally:
        repo.close()


def test_uses_of_definition_honors_global_symbol_name(tmp_path: Path):
    files = {
        "a.demo": "def shared():\n",
        "b.demo": "def shared():\n",
        "ca.demo": "import a: shared\ndef ca(): call:shared\n",
        "cb.demo": "import b: shared\ndef cb(): call:shared\n",
    }
    local = _activate(tmp_path, _reg(DemoPack()), files, name="local")
    try:
        hits = nav.uses_of_definition(local, "shared", "a.demo",
                                      pack_registry=_reg(DemoPack()))
        assert [hit["file"] for hit in hits] == ["ca.demo"]
    finally:
        local.close()
    glob = _activate(tmp_path, _reg(GlobalDemoPack()), files, name="global")
    try:
        hits = nav.uses_of_definition(glob, "shared", "a.demo",
                                      pack_registry=_reg(GlobalDemoPack()))
        assert [hit["file"] for hit in hits] == ["ca.demo", "cb.demo"]
    finally:
        glob.close()


def test_diagnostics_buckets_parse_errors_and_graph_stale(tmp_path: Path):
    reg = _reg(DemoPack())
    repo = _activate(tmp_path, reg, {
        "diag.demo": "def work(): call:missing, ext:io__read, dyn:obj__meth\n",
        "broken.demo": "!ERROR\ndef ok():\n",
    })
    try:
        result = nav.diagnostics(repo, "diag.demo", pack_registry=reg)
        assert [ref["target_name"] for ref in result["unresolved"]] == ["missing"]
        assert [ref["target_name"] for ref in result["external"]] == ["io.read"]
        assert result["graph_stale"] is False
        broken = nav.diagnostics(repo, "broken.demo", pack_registry=reg)
        assert len(broken["parse_errors"]) == 1
        _write(repo.root, {"diag.demo": "def work(): call:missing\n"})
        live = nav.diagnostics(repo, "diag.demo", pack_registry=reg)
        assert live["graph_stale"] is True
        assert live["revision"] != live["indexed_revision"]
    finally:
        repo.close()


def test_store_quarantine_preserves_sibling_journal(tmp_path: Path):
    reg = _reg(DemoPack())
    root = tmp_path / "repo"
    root.mkdir()
    _write(root, {"a.demo": "def a():\n"})
    repo = nav.activate_repo(root, state_dir=tmp_path / "state", pack_registry=reg)
    store_path = repo.store_path
    repo.close()
    target = _write(root, {"b.demo": b"def b():\n"})["b.demo"]
    pre = target.read_bytes()
    target.write_bytes(b"def b2():\n")
    post = target.read_bytes()
    j = journal.open_journal(store_path)
    try:
        journal.record_batch(j, "batch", [
            journal.JournalEntry("b.demo", hashlib.sha256(post).hexdigest(),
                                 pre, hashlib.sha256(pre).hexdigest())])
    finally:
        journal.close_journal(j)
    graph, _ = store.open_store(store_path, pack_registry=reg)
    graph.conn.execute("MATCH (m:Meta {k: $k}) SET m.v = '1'",
                       {"k": store.SCHEMA_VERSION_KEY})
    store.close_store(graph)

    rebuilt = nav.activate_repo(root, state_dir=tmp_path / "state", pack_registry=reg)
    try:
        assert rebuilt.rebuilt is not None
        assert rebuilt.rebuilt["reason"] == "schema_version_mismatch"
        assert rebuilt.journal_path.is_file()
        j = rebuilt.open_journal()
        try:
            assert journal.peek_last(j, rebuilt.root, "b.demo").ok
        finally:
            journal.close_journal(j)
    finally:
        rebuilt.close()


def test_store_locked_and_recovery_before_index(tmp_path: Path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    reg = _reg(DemoPack())

    def locked(*_args, **_kwargs):
        raise store.StoreLockedError(tmp_path / "db", 5.0, "held by test")

    monkeypatch.setattr(nav.store, "open_store", locked)
    with pytest.raises(nav.NavError) as refused:
        nav.activate_repo(root, state_dir=tmp_path / "state", pack_registry=reg)
    assert refused.value.code == "store_locked"
    assert "held by test" in refused.value.message
    monkeypatch.undo()

    calls: list[str] = []
    real_recover = journal.recover_on_activate
    real_index = nav.indexer.index_repo

    def recover(*args, **kwargs):
        calls.append("recover")
        return real_recover(*args, **kwargs)

    def index(*args, **kwargs):
        calls.append("index")
        return real_index(*args, **kwargs)

    monkeypatch.setattr(nav.journal, "recover_on_activate", recover)
    monkeypatch.setattr(nav.indexer, "index_repo", index)
    repo = nav.activate_repo(root, state_dir=tmp_path / "state2", pack_registry=reg)
    try:
        assert calls == ["recover", "index"]
    finally:
        repo.close()