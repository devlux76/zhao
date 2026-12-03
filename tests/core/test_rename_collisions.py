"""Regression tests for rename binding collisions and reference capture (PR #107)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from zhao import rename
from zhao.sdk import Analysis

from tests.core.test_rename import RenameDemoPack, _reg, _setup


class ScopeAwarePack(RenameDemoPack):
    """RenameDemoPack plus function parameters so shadowing is visible."""

    def analyze(self, tree) -> Analysis:
        base = super().analyze(tree)
        functions = []
        offset = 0
        for raw in tree.source.splitlines(keepends=True):
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("def ") and "(" in line and ")" in line:
                params = line[line.index("(") + 1 : line.index(")")]
                names: set[str] = set()
                for part in params.split(","):
                    part = part.strip().split("=", 1)[0].strip().lstrip("*")
                    if part.isidentifier():
                        names.add(part)
                functions.append(
                    SimpleNamespace(
                        start_byte=offset,
                        end_byte=offset + len(raw),
                        names=names,
                        has_star="*" in params,
                    )
                )
            offset += len(raw)
        bindings = SimpleNamespace(
            module_defs=base.bindings.module_defs,
            module_other=base.bindings.module_other,
            functions=tuple(functions),
            classes=(),
        )
        return Analysis(bindings, base.import_sites, base.exports)


def test_rename_refuses_assignment_collision_in_defining_module(tmp_path: Path):
    """A module-level assignment with the new name would capture every reference."""
    reg = _reg(RenameDemoPack())
    repo = _setup(tmp_path, {"a.rpack": "let taken = 1\ndef foo(): return 1\n"}, reg)
    try:
        res = rename.preview_rename(repo, "a.rpack", "foo", "taken", strict=True, pack_registry=reg)
        assert res["ok"] is False
        assert res["error"]["code"] == "collision"
        assert res["error"]["path"] == "a.rpack"
        assert (repo.root / "a.rpack").read_text(encoding="utf-8") == "let taken = 1\ndef foo(): return 1\n"
    finally:
        repo.close()


def test_rename_refuses_existing_definition_collision(tmp_path: Path):
    """Another definition at the same scope keeps refusing as a collision."""
    reg = _reg(RenameDemoPack())
    repo = _setup(tmp_path, {"a.rpack": "def foo(): return 1\ndef taken(): return 2\n"}, reg)
    try:
        res = rename.preview_rename(repo, "a.rpack", "foo", "taken", strict=True, pack_registry=reg)
        assert res["ok"] is False
        assert res["error"]["code"] == "collision"
        assert res["error"]["path"] == "a.rpack"
    finally:
        repo.close()


def test_rename_refuses_import_collision_in_defining_module(tmp_path: Path):
    """A module-level import with the new name is also a collision scope."""
    reg = _reg(RenameDemoPack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "import b: taken\ndef foo(): return 1\n",
            "b.rpack": "def taken(): return 2\n",
        },
        reg,
    )
    try:
        res = rename.preview_rename(repo, "a.rpack", "foo", "taken", strict=True, pack_registry=reg)
        assert res["ok"] is False
        assert res["error"]["code"] == "collision"
        assert res["error"]["path"] == "a.rpack"
    finally:
        repo.close()


def test_rename_refuses_parameter_capture_at_use_site(tmp_path: Path):
    """Rewriting foo() to bar() must not turn it into a call to the bar parameter."""
    reg = _reg(ScopeAwarePack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "caller.rpack": "import a: foo\ndef run(bar): call(foo)\n",
        },
        reg,
    )
    try:
        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", strict=True, pack_registry=reg)
        assert res["ok"] is False
        assert res["error"]["code"] == "collision"
        assert res["error"]["path"] == "caller.rpack"
        assert (repo.root / "caller.rpack").read_text(encoding="utf-8") == "import a: foo\ndef run(bar): call(foo)\n"
    finally:
        repo.close()


def test_rename_refuses_competing_import_of_new_name(tmp_path: Path):
    """A second import binding the new name makes the rewritten call ambiguous."""
    reg = _reg(RenameDemoPack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "b.rpack": "def bar(): return 2\n",
            "caller.rpack": "import a: foo\nimport b: bar\ndef run(): call(foo)\n",
        },
        reg,
    )
    try:
        res = rename.preview_rename(repo, "a.rpack", "foo", "bar", strict=True, pack_registry=reg)
        assert res["ok"] is False
        assert res["error"]["code"] == "collision"
        assert res["error"]["path"] == "caller.rpack"
    finally:
        repo.close()


def test_rename_legitimate_new_name_still_passes(tmp_path: Path):
    """A non-colliding rename through a parameterized caller still applies."""
    reg = _reg(ScopeAwarePack())
    repo = _setup(
        tmp_path,
        {
            "a.rpack": "def foo(): return 1\n",
            "caller.rpack": "import a: foo\ndef run(bar): call(foo)\n",
        },
        reg,
    )
    try:
        prev = rename.preview_rename(repo, "a.rpack", "foo", "baz", strict=True, pack_registry=reg)
        assert prev["ok"] is True
        assert "call(baz)" in prev["diff"]
        applied = rename.apply_rename(repo, "a.rpack", "foo", "baz", pack_registry=reg)
        assert applied["ok"] is True and applied["applied"] is True
        assert (repo.root / "caller.rpack").read_text(encoding="utf-8") == (
            "import a: baz\ndef run(bar): call(baz)\n"
        )
    finally:
        repo.close()
