"""Tests for v2 graph-checked cross-file symbol rename (zhao.rename)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zhao import checks, indexer, journal, nav, rename
from zhao.plugins import PackRegistry
from zhao.sdk import (
    CALL_REF_KIND,
    Analysis,
    BaseLanguagePack,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
    RenameContext,
    RenameImportSite,
    UncertaintySite,
)

# --- Synthetic zero-wheel pack exercising every v2 rename SDK hook ---------


class _FakeNode:
    def __init__(
        self,
        ntype: str,
        start: int,
        end: int,
        text: bytes,
        children: list[_FakeNode] | None = None,
        *,
        is_missing: bool = False,
    ) -> None:
        self.type = ntype
        self.start_byte = start
        self.end_byte = end
        self.text = text
        self.children = children or []
        self.is_missing = is_missing

    def named_descendant_for_byte_range(self, start: int, end: int) -> _FakeNode | None:
        for child in self.children:
            if child.start_byte <= start and end <= child.end_byte:
                deeper = child.named_descendant_for_byte_range(start, end)
                if deeper is not None:
                    return deeper
                if (child.start_byte, child.end_byte) == (start, end):
                    return child
        if (self.start_byte, self.end_byte) == (start, end):
            return self
        return None


class RenameDemoPack(BaseLanguagePack):
    """Synthetic ``.rpack`` language pack covering all BaseLanguagePack rename hooks."""

    language_id = "rpack"
    display_name = "RenamePack"
    extensions = (".rpack",)

    def __init__(self, *, extra_unc: bool = False) -> None:
        self._extra_unc = extra_unc

    def parse(self, path: str, source: bytes):
        nodes: list[_FakeNode] = []
        comments: list[tuple[int, int]] = []
        if b"!ERROR" in source:
            idx = source.index(b"!ERROR")
            nodes.append(_FakeNode("ERROR", idx, idx + 6, b"!ERROR"))

        offset = 0
        for raw in source.splitlines(keepends=True):
            text = raw.decode("utf-8", "replace")
            if "#" in text:
                c_idx = text.index("#")
                comments.append((offset + c_idx, offset + len(raw)))
            # call(name) or seg(mod.name)
            for m in re.finditer(rb"(?:call|seg)\(([A-Za-z0-9_./?!]+)\)", raw):
                span_s, span_e = offset + m.start(), offset + m.end()
                inner_s, inner_e = offset + m.start(1), offset + m.end(1)
                if raw[m.start() : m.start() + 3] == b"seg":
                    nodes.append(_FakeNode("seg_call", span_s, span_e, raw[m.start() : m.end()]))
                else:
                    ident = _FakeNode("ident", inner_s, inner_e, m.group(1))
                    nodes.append(_FakeNode("call", span_s, span_e, raw[m.start() : m.end()], [ident]))
            offset += len(raw)

        root = _FakeNode("module", 0, len(source), source, nodes)
        return SimpleNamespace(path=path, source=source, root_node=root, comments=comments)

    def extract(self, tree, source: bytes) -> Extraction:
        symbols: list[ExtractedSymbol] = []
        refs: list[ExtractedRef] = []
        imports: list[ExtractedImport] = []
        offset = 0
        for raw in source.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace").strip()
            end = offset + len(raw)
            if line.startswith("import "):
                rest = line[7:].strip()
                if ":" in rest:
                    mod, spec = [p.strip() for p in rest.split(":", 1)]
                    src_n, bound = ([p.strip() for p in spec.split(" as ", 1)] if " as " in spec else (spec, spec))
                    imports.append(ExtractedImport(mod, (bound,), (src_n,), None))
                else:
                    imports.append(ExtractedImport(rest, (rest,), (), None))
            elif line.startswith(("def ", "route ", "test ")) and "(" in line and ":" in line:
                kind = line.split(" ", 1)[0]
                sym_kind = "function" if kind == "def" else kind
                header, _body = line[len(kind) + 1 :].split(":", 1)
                name = header[: header.index("(")].strip()
                body_start = offset + raw.index(b":") + 1
                symbols.append(ExtractedSymbol(name, sym_kind, offset, end, body_start, end))
                for m in re.finditer(rb"(?:call|seg)\(([A-Za-z0-9_./?!]+)\)", raw):
                    target = m.group(1).decode("utf-8")
                    target = target.removeprefix("seg:")
                    if "." in target:
                        target = target.rsplit(".", 1)[-1]
                    refs.append(ExtractedRef(target, CALL_REF_KIND, offset + m.start(), offset + m.end(), name))
            offset = end
        return Extraction(tuple(symbols), tuple(refs), tuple(imports))

    def analyze(self, tree) -> Analysis:
        module_defs: dict[str, int] = {}
        module_other: dict[str, int] = {}
        imports = []
        offset = 0
        for raw in tree.source.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("import "):
                rest = line[7:].strip()
                if ":" in rest:
                    mod, spec = [p.strip() for p in rest.split(":", 1)]
                    src_n, bound = ([p.strip() for p in spec.split(" as ", 1)] if " as " in spec else (spec, spec))
                    imports.append((offset, offset + len(raw), ExtractedImport(mod, (bound,), (src_n,), None)))
                else:
                    imports.append((offset, offset + len(raw), ExtractedImport(rest, (rest,), (), None)))
            elif line.startswith("def ") and "(" in line:
                name = line[4 : line.index("(")].strip()
                module_defs[name] = offset
            elif line.startswith("let ") and "=" in line:
                name = line[4 : line.index("=")].strip()
                module_other[name] = offset
            offset += len(raw)
        bindings = SimpleNamespace(module_defs=module_defs, module_other=module_other, functions=(), classes=())
        return Analysis(bindings, tuple(imports))

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        clean = module.lstrip(".")
        return (f"{clean.replace('.', '/')}.rpack",)

    def sibling_scope(self, name_path: str) -> str:
        parts = name_path.split("/")
        if len(parts) == 3 and parts[2].isdigit():
            return parts[0]
        return super().sibling_scope(name_path)

    def rename_identifier(self, name_path: str) -> str:
        parts = name_path.split("/")
        if len(parts) == 3 and parts[2].isdigit():
            return parts[1]
        return super().rename_identifier(name_path)

    def renamed_name_path(self, name_path: str, new_name: str) -> str:
        parts = name_path.split("/")
        if len(parts) == 3 and parts[2].isdigit():
            return f"{parts[0]}/{new_name}/{parts[2]}"
        return super().renamed_name_path(name_path, new_name)

    def is_renameable_symbol(self, sym: Mapping[str, Any]) -> bool:
        return sym.get("kind") not in ("route", "test")

    def is_valid_identifier(self, name: str, kind: str = "") -> bool:
        if name == "reserved":
            return False
        base = name[:-1] if name.endswith(("?", "!")) else name
        return bool(base) and base.isidentifier()

    def definition_name_range(self, tree, byte: int) -> tuple[int, int] | None:
        line_end = tree.source.find(b"\n", byte)
        line = tree.source[byte : (len(tree.source) if line_end == -1 else line_end)]
        m = re.match(rb"(?:def|route|test)\s+([A-Za-z0-9_/?!]+)\(", line)
        if not m:
            return None
        full = m.group(1)
        parts = full.split(b"/")
        if len(parts) == 3 and parts[2].isdigit():
            s = byte + m.start(1) + len(parts[0]) + 1
            return (s, s + len(parts[1]))
        return (byte + m.start(1), byte + m.end(1))

    def reference_name_node(self, node: Any):
        if node.type == "call" and node.children:
            return node.children[0]
        return None

    def reference_segment_range(
        self, node: Any, old: bytes, own: bytes | None = None
    ) -> tuple[int, int] | None:
        if node.type == "seg_call" and old in node.text:
            idx = node.text.rfind(old)
            return (node.start_byte + idx, node.start_byte + idx + len(old))
        return None

    def rename_import_sites(self, tree) -> Iterable[RenameImportSite]:
        sites: list[RenameImportSite] = []
        offset = 0
        for raw in tree.source.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace")
            stripped = line.strip()
            if stripped.startswith("import ") and ":" in stripped:
                mod_part, spec_part = stripped[7:].split(":", 1)
                mod = mod_part.strip()
                spec = spec_part.strip()
                src_n, bound = ([p.strip() for p in spec.split(" as ", 1)] if " as " in spec else (spec, spec))
                colon = raw.index(b":")
                name_start = offset + raw.index(src_n.encode("utf-8"), colon)
                sites.append(
                    RenameImportSite(
                        name_start=name_start,
                        name_end=name_start + len(src_n.encode("utf-8")),
                        source_name=src_n,
                        bound_name=bound,
                        module=mod,
                        statement_start=offset,
                    )
                )
            offset += len(raw)
        return sites

    def is_reexport_import(self, file: str, module: str) -> bool:
        return module.startswith(".")

    def is_non_code_span(self, tree, start: int, end: int) -> bool:
        return any(cs <= start and end <= ce for cs, ce in tree.comments)

    def extra_rename_uncertainty(self, ctx: RenameContext) -> Iterable[UncertaintySite]:
        if not self._extra_unc:
            return ()
        out: list[UncertaintySite] = []
        old = self.rename_identifier(ctx.name_path).encode("utf-8")
        for f in ctx.pack_files():
            if f == ctx.path:
                continue
            src = ctx.read_source(f)
            if src and b"dynamic:" + old in src:
                idx = src.index(b"dynamic:" + old)
                out.append(UncertaintySite(f, idx, idx + len(b"dynamic:" + old), "dynamic_corpus_ref", None))
        return out


def _reg(*packs: BaseLanguagePack) -> PackRegistry:
    return PackRegistry(packs={p.language_id: p for p in packs})


def _setup(tmp_path: Path, files: dict[str, str], reg: PackRegistry) -> nav.Repo:
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return nav.activate_repo(root, state_dir=tmp_path / "state", pack_registry=reg)


# --- 1. Clean cross-file preview, apply, reindex & undo --------------------


def test_clean_cross_file_rename_preview_apply_and_undo(tmp_path: Path):
    reg = _reg(RenameDemoPack())
    files = {
        "arith.rpack": "def add(): return 1\n",
        "caller.rpack": "import arith: add\ndef run(): call(add)\n",
        "aliased.rpack": "import arith: add as plus\ndef use(): call(plus)\n",
        "segment.rpack": "import arith: add\ndef use_seg(): seg(arith.add)\n",
    }
    repo = _setup(tmp_path, files, reg)
    try:
        prev = rename.preview_rename(repo, "arith.rpack", "add", "sum_vals", pack_registry=reg)
        assert prev["ok"] is True
        assert prev["uncertainty"] == []
        kinds = {(s["file"], s["kind"]) for s in prev["sites"]}
        assert ("arith.rpack", "definition") in kinds
        assert ("caller.rpack", "import") in kinds
        assert ("caller.rpack", "use") in kinds
        assert ("aliased.rpack", "import") in kinds
        assert ("segment.rpack", "use") in kinds
        # Preview mutates nothing
        assert (repo.root / "arith.rpack").read_text() == "def add(): return 1\n"

        res = rename.apply_rename(repo, "arith.rpack", "add", "sum_vals", pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True and res["batch_id"]
        assert (repo.root / "arith.rpack").read_text() == "def sum_vals(): return 1\n"
        assert (repo.root / "caller.rpack").read_text() == "import arith: sum_vals\ndef run(): call(sum_vals)\n"
        # Alias preserved while source name updated
        assert (repo.root / "aliased.rpack").read_text() == "import arith: sum_vals as plus\ndef use(): call(plus)\n"
        # reference_segment_range updated segment
        assert (repo.root / "segment.rpack").read_text() == "import arith: sum_vals\ndef use_seg(): seg(arith.sum_vals)\n"

        # Targeted reindex updated graph
        assert nav.uses_of_definition(repo, "sum_vals", "arith.rpack", pack_registry=reg)

        # Single undo_batch restores all files byte-identically
        j = repo.open_journal()
        try:
            u = journal.undo_batch(j, repo.root, res["batch_id"], store=repo.store, pack_registry=reg)
            assert u.ok is True
        finally:
            journal.close_journal(j)
        for rel, orig in files.items():
            assert (repo.root / rel).read_text() == orig
    finally:
        repo.close()


# --- 2. Scoped / arity-preserving rename -----------------------------------


def test_scoped_arity_rename_and_scope_collision(tmp_path: Path):
    reg = _reg(RenameDemoPack())
    files = {
        "m.rpack": "def Mod/note/2(): return 1\ndef Mod/other/2(): return 2\ndef Other/record/2(): return 3\n",
    }
    repo = _setup(tmp_path, files, reg)
    try:
        # Different scope (Other/record/2) does NOT collide with Mod/note/2 -> record
        ok = rename.apply_rename(repo, "m.rpack", "Mod/note/2", "record", pack_registry=reg)
        assert ok["ok"] is True and ok["applied"] is True
        assert "def Mod/record/2():" in (repo.root / "m.rpack").read_text()

        # Same scope collision (Mod/other/2 already exists)
        col = rename.preview_rename(repo, "m.rpack", "Mod/record/2", "other", pack_registry=reg)
        assert col["ok"] is False and col["error"]["code"] == "collision"
    finally:
        repo.close()


# --- 3. All refusal gates --------------------------------------------------


def test_rename_refusal_gates(tmp_path: Path):
    reg = _reg(RenameDemoPack())
    files = {
        "a.rpack": "def foo(): return 1\nroute get_root(): return 0\n",
        "caller.rpack": "import a: foo\nlet taken = 1\ndef run(): call(foo)\n",
        "dup.rpack": "def ModA/x(): return 1\ndef ModB/x(): return 2\n",
    }
    repo = _setup(tmp_path, files, reg)
    try:
        # outside_active_root
        assert rename.preview_rename(repo, "../esc.rpack", "foo", "bar", pack_registry=reg)["error"]["code"] == "outside_active_root"
        # unsupported_language (0-pack registry)
        unsup = rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=PackRegistry(packs={}))
        assert unsup["error"]["code"] == "unsupported_language" and unsup["error"]["suffix"] == ".rpack"
        # missing_file & unindexed_file
        assert rename.preview_rename(repo, "missing.rpack", "foo", "bar", pack_registry=reg)["error"]["code"] == "missing_file"
        (repo.root / "new.rpack").write_text("def z(): return 0\n", encoding="utf-8")
        assert rename.preview_rename(repo, "new.rpack", "z", "y", pack_registry=reg)["error"]["code"] == "unindexed_file"
        # unknown_target (missing symbol + non-renameable route)
        assert rename.preview_rename(repo, "a.rpack", "nope", "bar", pack_registry=reg)["error"]["code"] == "unknown_target"
        assert rename.preview_rename(repo, "a.rpack", "get_root", "new_root", pack_registry=reg)["error"]["code"] == "unknown_target"
        # ambiguous_target
        amb = rename.preview_rename(repo, "dup.rpack", "x", "y", pack_registry=reg)
        assert amb["error"]["code"] == "ambiguous_target" and len(amb["error"]["candidates"]) == 2
        # invalid_identifier
        assert rename.preview_rename(repo, "a.rpack", "foo", "reserved", pack_registry=reg)["error"]["code"] == "invalid_identifier"
        # caller module-scope collision
        assert rename.preview_rename(repo, "a.rpack", "foo", "taken", pack_registry=reg)["error"]["code"] == "collision"
        # stale_revision (pinned mismatch)
        assert rename.preview_rename(repo, "a.rpack", "foo", "bar", revision="deadbeef", pack_registry=reg)["error"]["code"] == "stale_revision"
        # stale_revision (external edit to affected caller)
        orig_caller = (repo.root / "caller.rpack").read_text()
        (repo.root / "caller.rpack").write_text(orig_caller + "# edited\n", encoding="utf-8")
        assert rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)["error"]["code"] == "stale_revision"
        (repo.root / "caller.rpack").write_text(orig_caller, encoding="utf-8")
        # syntax_rejected when post-splice triggers parse ERROR
        # Temporarily allow "!ERROR" as valid identifier via subclass to isolate syntax_rejected
        class LooseIdPack(RenameDemoPack):
            def is_valid_identifier(self, name: str, kind: str = "") -> bool:
                return True

        syn = rename.preview_rename(repo, "a.rpack", "foo", "!ERROR", pack_registry=_reg(LooseIdPack()))
        assert syn["ok"] is False and syn["error"]["code"] == "syntax_rejected"
    finally:
        repo.close()


# --- 4. Uncertainty, is_non_code_span, re-exports, extra_rename_uncertainty -


def test_uncertainty_non_code_span_strings_reexports_and_extra(tmp_path: Path):
    reg = _reg(RenameDemoPack(extra_unc=True))
    files = {
        "a.rpack": "def foo(): return 1 # mention foo in comment\n",
        "b.rpack": 'import a: foo\ndef run(): call(foo) # foo comment\n',
    }
    repo = _setup(tmp_path, files, reg)
    try:
        # Comments (is_non_code_span == True) pass strict=True with zero uncertainty
        clean = rename.preview_rename(repo, "a.rpack", "foo", "bar", strict=True, pack_registry=reg)
        assert clean["ok"] is True and clean["uncertainty"] == []

        # String literal mention (is_non_code_span == False) triggers scope_uncertain under strict=True
        (repo.root / "b.rpack").write_text('import a: foo\ndef run(): call(foo); "foo"\n', encoding="utf-8")
        indexer.index_paths(repo.root, repo.store, ["b.rpack"], pack_registry=reg)
        unc = rename.preview_rename(repo, "a.rpack", "foo", "bar", strict=True, pack_registry=reg)
        assert unc["ok"] is False and unc["error"]["code"] == "scope_uncertain"
        assert any(u["reason"] == "unresolved_occurrence" for u in unc["error"]["uncertainty"])

        # strict=False applies provable sites and preserves string literal with warnings
        applied = rename.apply_rename(repo, "a.rpack", "foo", "bar", strict=False, pack_registry=reg)
        assert applied["ok"] is True and applied["applied"] is True
        assert applied["warnings"] == unc["error"]["uncertainty"]
        assert '"foo"' in (repo.root / "b.rpack").read_text()
        assert "call(bar)" in (repo.root / "b.rpack").read_text()
    finally:
        repo.close()

    # Re-export binding + extra_rename_uncertainty
    reg2 = _reg(RenameDemoPack(extra_unc=True))
    files2 = {
        "a.rpack": "def foo(): return 1\n",
        "reexp.rpack": "import .a: foo\n",
        "other.rpack": "def z(): dynamic:foo\n",
    }
    repo2 = _setup(tmp_path / "r2", files2, reg2)
    try:
        ref = rename.preview_rename(repo2, "a.rpack", "foo", "bar", strict=True, pack_registry=reg2)
        assert ref["ok"] is False and ref["error"]["code"] == "scope_uncertain"
        reasons = {u["reason"] for u in ref["error"]["uncertainty"]}
        assert "reexport_binding" in reasons
        assert "dynamic_corpus_ref" in reasons

        # Under strict=False, re-export binding is STILL rewritten
        ap = rename.apply_rename(repo2, "a.rpack", "foo", "bar", strict=False, pack_registry=reg2)
        assert ap["ok"] is True and ap["applied"] is True
        assert (repo2.root / "reexp.rpack").read_text() == "import .a: bar\n"
    finally:
        repo2.close()


# --- 5. Atomicity, rollback & check=True integration -----------------------


def test_apply_rename_rollback_and_check_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg = _reg(RenameDemoPack())
    files = {
        "a.rpack": "def foo(): return 1\n",
        "b.rpack": "import a: foo\ndef run(): call(foo)\n",
    }
    repo = _setup(tmp_path, files, reg)
    try:
        # check=True failing aborts with zero writes
        monkeypatch.setattr(
            checks,
            "check_repo",
            lambda *a, **kw: checks.CheckResult(False, [checks.ImageCheck("img", "d1", 1, error="fail")]),
        )
        chk = rename.apply_rename(repo, "a.rpack", "foo", "bar", check=True, pack_registry=reg)
        assert chk["ok"] is False and chk["error"]["code"] == "check_failed"
        assert (repo.root / "a.rpack").read_text() == files["a.rpack"]

        # Mid-batch atomic_write OSError rolls back first file cleanly
        real_write = journal.atomic_write
        count = 0

        def fail_2nd(path: Path, data: bytes, *, root: Path | None = None) -> None:
            nonlocal count
            count += 1
            if count == 2:
                raise OSError("injected failure")
            real_write(path, data, root=root)

        monkeypatch.setattr(journal, "atomic_write", fail_2nd)
        rb = rename.apply_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)
        assert rb["ok"] is False and rb["error"]["code"] == "write_failed"
        assert (repo.root / "a.rpack").read_text() == files["a.rpack"]
        assert (repo.root / "b.rpack").read_text() == files["b.rpack"]
    finally:
        repo.close()


# --- 6. Iteration 2 regression tests ---------------------------------------


def test_rename_aliased_import_no_false_collision(tmp_path: Path):
    """Aliased import does not introduce new_name into module scope; no false collision."""
    reg = _reg(RenameDemoPack())
    files = {
        "arith.rpack": "def add(): return 1\n",
        "aliased.rpack": "import arith: add as plus\ndef sum_vals(): return 99\ndef run(): call(plus)\n",
    }
    repo = _setup(tmp_path, files, reg)
    try:
        res = rename.apply_rename(repo, "arith.rpack", "add", "sum_vals", pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True
        assert (repo.root / "arith.rpack").read_text() == "def sum_vals(): return 1\n"
        assert (repo.root / "aliased.rpack").read_text() == (
            "import arith: sum_vals as plus\ndef sum_vals(): return 99\ndef run(): call(plus)\n"
        )
    finally:
        repo.close()


def test_rename_reverse_importer_uncertainty_caught_by_strict(tmp_path: Path):
    """Whole-module reverse importers with unresolved mentions must trigger scope_uncertain."""
    reg = _reg(RenameDemoPack())
    files = {
        "arith.rpack": "def add(): return 1\n",
        "rev.rpack": 'import arith\ndef run(): x = "add"\n',
    }
    repo = _setup(tmp_path, files, reg)
    try:
        prev = rename.preview_rename(repo, "arith.rpack", "add", "sum_vals", strict=True, pack_registry=reg)
        assert prev["ok"] is False and prev["error"]["code"] == "scope_uncertain"
        assert any(u["file"] == "rev.rpack" and u["reason"] == "unresolved_occurrence" for u in prev["error"]["uncertainty"])
    finally:
        repo.close()


def test_rename_missing_definition_name_range_returns_unknown_target(tmp_path: Path):
    """When definition_name_range returns None and bytes don't match, refuse unknown_target."""
    class NoDefRangePack(RenameDemoPack):
        def definition_name_range(self, tree, byte: int):
            return None

    reg = _reg(NoDefRangePack())
    repo = _setup(tmp_path, {"a.rpack": "def foo(): return 1\n"}, reg)
    try:
        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", pack_registry=reg)
        assert res["ok"] is False and res["error"]["code"] == "unknown_target"
    finally:
        repo.close()

