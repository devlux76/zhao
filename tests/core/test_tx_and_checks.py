"""Tests for v2 transactions (tx, tx_commit) and container checks (checks)."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO

import pytest

from zhao import checks, indexer as zindexer, journal, nav, trail, tx, tx_commit
from zhao.plugins import PackRegistry
from zhao.sdk import (
    BODY_AMBIGUOUS,
    BODY_EMPTY,
    BODY_OK,
    CALL_REF_KIND,
    Analysis,
    BaseLanguagePack,
    CheckSpec,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
    file_diagnostics,
    json_diagnostics,
)

# --- Synthetic zero-wheel pack for structural tx + checks tests ------------


class TxDemoPack(BaseLanguagePack):
    """Multi-line synthetic pack (``.demo``) exercising all tx & check hooks."""

    language_id = "txdemo"
    display_name = "TxDemo"
    extensions = (".demo",)
    default_indent = "    "

    def __init__(
        self, spec: CheckSpec | None = None, *, newline_inclusive: bool = False
    ) -> None:
        self._spec = spec
        self._newline_inclusive = newline_inclusive

    def check_spec(self) -> CheckSpec | None:
        return self._spec

    def parse(self, path: str, source: bytes):
        children = []
        if b"!ERROR" in source:
            idx = source.index(b"!ERROR")
            children.append(
                SimpleNamespace(
                    type="ERROR", is_missing=False, start_byte=idx, end_byte=idx + 6, children=[]
                )
            )
        root = SimpleNamespace(
            type="module", is_missing=False, start_byte=0, end_byte=len(source), children=children
        )
        return SimpleNamespace(path=path, source=source, root_node=root)

    def extract(self, tree, source: bytes) -> Extraction:
        symbols: list[ExtractedSymbol] = []
        refs: list[ExtractedRef] = []
        imports: list[ExtractedImport] = []
        lines = source.splitlines(keepends=True)
        offsets: list[int] = []
        pos = 0
        for raw in lines:
            offsets.append(pos)
            pos += len(raw)

        i = 0
        while i < len(lines):
            raw = lines[i]
            line = raw.decode("utf-8", "replace")
            stripped = line.strip()
            off = offsets[i]
            if stripped.startswith("import "):
                mod, spec = [p.strip() for p in stripped[7:].split(":", 1)]
                src_name, bound = ([p.strip() for p in spec.split(" as ", 1)] if " as " in spec else (spec, spec))
                imports.append(ExtractedImport(mod, (bound,), (src_name,), None))
                i += 1
                continue
            if stripped.startswith("def ") and "(" in stripped and ":" in stripped:
                indent = len(raw) - len(raw.lstrip(b" \t"))
                header = stripped[4 : stripped.index(":")]
                name = header[: header.index("(")].strip()
                start_byte = off + indent
                j = i + 1
                body_lines: list[int] = []
                while j < len(lines):
                    nxt = lines[j]
                    if nxt.strip() == b"":
                        j += 1
                        continue
                    nxt_indent = len(nxt) - len(nxt.lstrip(b" \t"))
                    if nxt_indent <= indent:
                        break
                    body_lines.append(j)
                    j += 1
                if stripped.endswith(": empty"):
                    end_byte = off + len(raw.rstrip(b"\r\n"))
                    symbols.append(
                        ExtractedSymbol(name, "function", start_byte, end_byte, end_byte, end_byte, body_status=BODY_EMPTY)
                    )
                    i += 1
                    continue
                if stripped.endswith(": ambig"):
                    end_byte = off + len(raw.rstrip(b"\r\n"))
                    symbols.append(
                        ExtractedSymbol(name, "function", start_byte, end_byte, end_byte, end_byte, body_status=BODY_AMBIGUOUS)
                    )
                    i += 1
                    continue
                if body_lines:
                    b_first = body_lines[0]
                    b_last = body_lines[-1]
                    b_first_raw = lines[b_first]
                    b_first_indent = len(b_first_raw) - len(b_first_raw.lstrip(b" \t"))
                    body_start = offsets[b_first] + b_first_indent
                    raw_last = lines[b_last]
                    body_end = offsets[b_last] + len(raw_last.rstrip(b"\r\n"))
                    end_byte = (
                        offsets[b_last] + len(raw_last)
                        if self._newline_inclusive
                        else body_end
                    )
                else:
                    body_start = off + raw.index(b":") + 2
                    body_end = off + len(raw.rstrip(b"\r\n"))
                    end_byte = off + len(raw) if self._newline_inclusive else body_end
                symbols.append(
                    ExtractedSymbol(name, "function", start_byte, end_byte, body_start, body_end, body_status=BODY_OK)
                )
                # Extract simple call(...) references inside body
                body_slice = source[body_start:body_end]
                for b_idx in body_lines:
                    b_text = lines[b_idx].decode("utf-8", "replace")
                    if "call(" in b_text:
                        c_pos = b_text.index("call(") + 5
                        c_end = b_text.index(")", c_pos)
                        target = b_text[c_pos:c_end].strip()
                        abs_s = offsets[b_idx] + c_pos
                        refs.append(ExtractedRef(target, CALL_REF_KIND, abs_s, abs_s + len(target), name))
                _ = body_slice
                i = j
                continue
            i += 1
        return Extraction(tuple(symbols), tuple(refs), tuple(imports))

    def analyze(self, tree) -> Analysis:
        imports = []
        offset = 0
        for raw in tree.source.splitlines(keepends=True):
            stripped = raw.decode("utf-8", "replace").strip()
            if stripped.startswith("import "):
                mod, spec = [p.strip() for p in stripped[7:].split(":", 1)]
                src_name, bound = ([p.strip() for p in spec.split(" as ", 1)] if " as " in spec else (spec, spec))
                imports.append((offset, offset + len(raw), ExtractedImport(mod, (bound,), (src_name,), None)))
            offset += len(raw)
        bindings = SimpleNamespace(module_defs={}, module_other={}, functions=(), classes=())
        return Analysis(bindings, tuple(imports))

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        return (f"{module.replace('.', '/')}.demo",)

    def delete_line_has_peers(self, tree, source: bytes, start: int, end: int) -> bool:
        line_start = source.rfind(b"\n", 0, start) + 1
        line_end = source.find(b"\n", end)
        line = source[line_start : (len(source) if line_end == -1 else line_end)]
        return b"; peer" in line

    def definition_name_range(self, tree, byte: int):
        return None

    def reference_name_node(self, node):
        return None


def _registry(*packs: BaseLanguagePack) -> PackRegistry:
    return PackRegistry(packs={p.language_id: p for p in packs})


def _empty_registry() -> PackRegistry:
    return PackRegistry(packs={})


def _activate(tmp_path: Path, files: dict[str, str], reg: PackRegistry) -> nav.Repo:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = repo_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return nav.activate_repo(repo_root, state_dir=tmp_path / "state", pack_registry=reg)


# --- 1. Zero-pack create_file, text_edit, revision pinning, undo -----------


def test_create_file_preview_apply_overwrite_undo_and_containment(tmp_path: Path):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"README.md": "hello\n"}, reg)
    try:
        # Preview does not mutate disk
        prev = tx.create_file(repo, "sub/new.txt", "line1\nline2\n", apply=False, pack_registry=reg)
        assert prev["ok"] is True and prev["applied"] is False
        assert prev["bytes_changed"] > 0
        assert not (repo.root / "sub" / "new.txt").exists()

        # Apply creates nested dirs + file + journals pre_image=None
        res = tx.create_file(repo, "sub/new.txt", "line1\nline2\n", apply=True, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True and res["batch_id"]
        assert (repo.root / "sub" / "new.txt").read_text() == "line1\nline2\n"

        # Existing without overwrite refuses already_exists
        refused = tx.create_file(repo, "sub/new.txt", "other\n", overwrite=False, apply=True, pack_registry=reg)
        assert refused["ok"] is False and refused["error"]["code"] == "already_exists"

        # Undo unlinks newly created file
        j = repo.open_journal()
        try:
            u = journal.undo_last(j, repo.root, "sub/new.txt", store=repo.store, pack_registry=reg)
            assert u.ok is True and u.created is True
        finally:
            journal.close_journal(j)
        assert not (repo.root / "sub" / "new.txt").exists()

        # Overwrite existing file + undo restores prior bytes
        ov = tx.create_file(repo, "README.md", "updated\n", overwrite=True, apply=True, pack_registry=reg)
        assert ov["ok"] is True and ov["applied"] is True
        assert (repo.root / "README.md").read_text() == "updated\n"
        j = repo.open_journal()
        try:
            u2 = journal.undo_last(j, repo.root, "README.md", store=repo.store, pack_registry=reg)
            assert u2.ok is True
        finally:
            journal.close_journal(j)
        assert (repo.root / "README.md").read_text() == "hello\n"

        # Containment refusal
        esc = tx.create_file(repo, "../outside.txt", "nope", apply=True, pack_registry=reg)
        assert esc["ok"] is False and esc["error"]["code"] == "outside_active_root"
    finally:
        repo.close()


def test_overwrite_refuses_externally_modified_indexed_file(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "A1\n"}, reg)
    try:
        (repo.root / "a.demo").write_text("A2-external\n")
        res = tx.create_file(
            repo, "a.demo", "A3\n", overwrite=True, apply=True, pack_registry=reg
        )
        assert res["ok"] is False and res["error"]["code"] == "stale_revision"
        assert (repo.root / "a.demo").read_text() == "A2-external\n"
    finally:
        repo.close()


def test_batch_create_file_honors_revision_pin(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "A1\n"}, reg)
    try:
        stale = "0" * 64
        res = tx.apply_batch(
            repo,
            [{
                "op": "create_file", "path": "a.demo", "content": "A2\n",
                "overwrite": True, "revision": stale,
            }],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "stale_revision"
        assert (repo.root / "a.demo").read_text() == "A1\n"
    finally:
        repo.close()


def test_text_edit_pinning_ambiguity_replace_all_and_missing(tmp_path: Path):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"notes.txt": "alpha beta alpha\n"}, reg)
    try:
        # Ambiguous match when replace_all=False
        amb = tx.text_edit(repo, "notes.txt", "alpha", "gamma", apply=False, pack_registry=reg)
        assert amb["ok"] is False and amb["error"]["code"] == "ambiguous_match"
        assert amb["error"]["occurrences"] == [0, 11]

        # Preview with replace_all=True returns revision without mutating
        prev = tx.text_edit(repo, "notes.txt", "alpha", "gamma", replace_all=True, apply=False, pack_registry=reg)
        assert prev["ok"] is True and prev["applied"] is False
        pin = prev["revision"]
        assert pin == journal.sha256_bytes(b"alpha beta alpha\n")
        assert (repo.root / "notes.txt").read_text() == "alpha beta alpha\n"

        # Apply pinned to revision succeeds
        res = tx.text_edit(repo, "notes.txt", "alpha", "gamma", revision=pin, replace_all=True, apply=True, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True
        assert (repo.root / "notes.txt").read_text() == "gamma beta gamma\n"

        # Stale revision refused after external edit
        (repo.root / "notes.txt").write_text("external\n", encoding="utf-8")
        stale = tx.text_edit(repo, "notes.txt", "external", "new", revision=pin, apply=True, pack_registry=reg)
        assert stale["ok"] is False and stale["error"]["code"] == "stale_revision"
        assert (repo.root / "notes.txt").read_text() == "external\n"

        # Missing file returns missing_file (never FileNotFoundError)
        miss = tx.text_edit(repo, "nope.txt", "a", "b", apply=False, pack_registry=reg)
        assert miss["ok"] is False and miss["error"]["code"] == "missing_file"

        # 0 matches -> unknown_target
        unk = tx.text_edit(repo, "notes.txt", "absent", "x", apply=False, pack_registry=reg)
        assert unk["ok"] is False and unk["error"]["code"] == "unknown_target"
    finally:
        repo.close()


# --- 2. Pack-backed structural ops & unsupported_language ------------------


def test_structural_ops_refuse_unsupported_language_with_zero_packs(tmp_path: Path):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"a.demo": "def foo():\n    return 1\n"}, reg)
    try:
        for res in (
            tx.replace_body(repo, "a.demo", "foo", "return 2", pack_registry=reg),
            tx.insert_adjacent(repo, "a.demo", "foo", "after", "def bar():\n    return 2\n", pack_registry=reg),
            tx.delete(repo, "a.demo", "foo", pack_registry=reg),
        ):
            assert res["ok"] is False
            assert res["error"]["code"] == "unsupported_language"
            assert res["error"]["suffix"] == ".demo"
    finally:
        repo.close()


def test_replace_body_identity_indent_empty_ambiguous_and_syntax(tmp_path: Path):
    reg = _registry(TxDemoPack())
    src = (
        "def foo():\n"
        "    x = 1\n"
        "\n"
        "    return x\n"
        "\n"
        "def empty_fn(): empty\n"
        "def ambig_fn(): ambig\n"
    )
    repo = _activate(tmp_path, {"a.demo": src}, reg)
    try:
        # Exact identity round-trip -> bytes_changed == 0, batch_id is None
        noop = tx.replace_body(repo, "a.demo", "foo", "x = 1\n\n    return x", apply=True, pack_registry=reg)
        assert noop["ok"] is True and noop["applied"] is True
        assert noop["bytes_changed"] == 0 and noop["batch_id"] is None

        # Relative indentation splice preserves blank lines with zero trailing spaces
        res = tx.replace_body(repo, "a.demo", "foo", "  y = 2\n\n  return y", apply=True, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True and res["batch_id"]
        assert (repo.root / "a.demo").read_text().startswith("def foo():\n    y = 2\n\n    return y\n")

        # include_signature replaces full definition
        sig = tx.replace_body(
            repo, "a.demo", "foo", "def foo(a):\n    return a", include_signature=True, apply=True, pack_registry=reg
        )
        assert sig["ok"] is True and "def foo(a):\n    return a\n" in (repo.root / "a.demo").read_text()

        # BODY_EMPTY -> empty_body; BODY_AMBIGUOUS -> ambiguous_target
        emp = tx.replace_body(repo, "a.demo", "empty_fn", "pass", pack_registry=reg)
        assert emp["ok"] is False and emp["error"]["code"] == "empty_body"
        amb = tx.replace_body(repo, "a.demo", "ambig_fn", "pass", pack_registry=reg)
        assert amb["ok"] is False and amb["error"]["code"] == "ambiguous_target"

        # Syntax error rejected with zero disk mutation
        before = (repo.root / "a.demo").read_bytes()
        syn = tx.replace_body(repo, "a.demo", "foo", "!ERROR", apply=True, pack_registry=reg)
        assert syn["ok"] is False and syn["error"]["code"] == "syntax_rejected"
        assert syn["validation"]["ok"] is False
        assert (repo.root / "a.demo").read_bytes() == before
    finally:
        repo.close()


def test_insert_adjacent_all_positions_and_collision(tmp_path: Path):
    reg = _registry(TxDemoPack())
    src = "def foo():\n    return 1\n"
    repo = _activate(tmp_path, {"a.demo": src}, reg)
    try:
        # Collision refused
        col = tx.insert_adjacent(repo, "a.demo", "foo", "after", "def foo():\n    return 2\n", apply=True, pack_registry=reg)
        assert col["ok"] is False and col["error"]["code"] == "collision"

        # before & after
        r1 = tx.insert_adjacent(repo, "a.demo", "foo", "before", "def pre():\n    return 0\n", apply=True, pack_registry=reg)
        assert r1["ok"] is True
        r2 = tx.insert_adjacent(repo, "a.demo", "foo", "after", "def post():\n    return 2\n", apply=True, pack_registry=reg)
        assert r2["ok"] is True

        # first_in_body & last_in_body
        r3 = tx.insert_adjacent(repo, "a.demo", "foo", "first_in_body", "step = 0", apply=True, pack_registry=reg)
        assert r3["ok"] is True
        r4 = tx.insert_adjacent(repo, "a.demo", "foo", "last_in_body", "done = 1", apply=True, pack_registry=reg)
        assert r4["ok"] is True
        text = (repo.root / "a.demo").read_text()
        assert text.index("def pre") < text.index("def foo") < text.index("def post")
        assert text.index("    step = 0") < text.index("    return 1") < text.index("    done = 1")
    finally:
        repo.close()


def test_delete_caller_guard_force_and_peers(tmp_path: Path):
    reg = _registry(TxDemoPack())
    files = {
        "a.demo": "def helper():\n    return 1\n\ndef peer_fn(): ; peer\n    return 2\n",
        "b.demo": "import a: helper\ndef main():\n    call(helper)\n",
    }
    repo = _activate(tmp_path, files, reg)
    try:
        # Peer declaration on same line -> ambiguous_target
        peer = tx.delete(repo, "a.demo", "peer_fn", apply=True, pack_registry=reg)
        assert peer["ok"] is False and peer["error"]["code"] == "ambiguous_target"

        # Active caller refuses has_callers when force=False
        guarded = tx.delete(repo, "a.demo", "helper", force=False, apply=True, pack_registry=reg)
        assert guarded["ok"] is False and guarded["error"]["code"] == "has_callers"
        assert guarded["error"]["callers"]

        # force=True succeeds
        forced = tx.delete(repo, "a.demo", "helper", force=True, apply=True, pack_registry=reg)
        assert forced["ok"] is True and forced["applied"] is True
        assert "def helper" not in (repo.root / "a.demo").read_text()
    finally:
        repo.close()


def test_insert_after_newline_inclusive_end_byte_stays_before_next_decl(
    tmp_path: Path,
):
    reg = _registry(TxDemoPack(newline_inclusive=True))
    src = "def foo():\n    return 1\ndef bar():\n    return 2\n"
    repo = _activate(tmp_path, {"a.demo": src}, reg)
    try:
        res = tx.insert_adjacent(
            repo,
            "a.demo",
            "foo",
            "after",
            "def post():\n    return 3\n",
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is True and res["applied"] is True
        text = (repo.root / "a.demo").read_text()
        assert text.index("def foo") < text.index("def post") < text.index("def bar")
        assert "def bar():\n    return 2\n" in text
    finally:
        repo.close()


def test_delete_newline_inclusive_end_byte_keeps_next_decl(tmp_path: Path):
    reg = _registry(TxDemoPack(newline_inclusive=True))
    src = "def foo():\n    return 1\ndef bar():\n    return 2\n"
    repo = _activate(tmp_path, {"a.demo": src}, reg)
    try:
        res = tx.delete(repo, "a.demo", "foo", force=True, apply=True, pack_registry=reg)
        assert res["ok"] is True and res["applied"] is True
        assert (repo.root / "a.demo").read_text() == "def bar():\n    return 2\n"
    finally:
        repo.close()


# --- 3. Multi-file apply_batch, overlap, rollback & fault injection --------


def test_apply_batch_multi_file_atomicity_overlap_and_undo(tmp_path: Path):
    reg = _registry(TxDemoPack())
    files = {"a.demo": "def foo():\n    return 1\n", "notes.txt": "old text\n"}
    repo = _activate(tmp_path, files, reg)
    try:
        assert tx.apply_batch(repo, [], pack_registry=reg)["error"]["code"] == "empty_batch"

        # Overlap conflict on same file
        ov = tx.apply_batch(
            repo,
            [
                {"op": "text_edit", "path": "notes.txt", "find": "old text", "replace": "new"},
                {"op": "text_edit", "path": "notes.txt", "find": "text", "replace": "word"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert ov["ok"] is False and ov["error"]["code"] == "overlap_conflict"

        # Single failing op aborts whole multi-file batch with zero mutation
        fail = tx.apply_batch(
            repo,
            [
                {"op": "text_edit", "path": "notes.txt", "find": "old", "replace": "new"},
                {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "!ERROR"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert fail["ok"] is False and fail["error"]["code"] == "syntax_rejected"
        assert (repo.root / "notes.txt").read_text() == "old text\n"

        # Multi-file heterogeneous batch commits under ONE batch_id
        ok = tx.apply_batch(
            repo,
            [
                {"op": "create_file", "path": "created.txt", "content": "fresh\n"},
                {"op": "text_edit", "path": "notes.txt", "find": "old", "replace": "new"},
                {"op": "replace_body", "path": "a.demo", "name_path": "foo", "code": "return 99"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert ok["ok"] is True and ok["applied"] is True and ok["batch_id"]
        assert (repo.root / "created.txt").read_text() == "fresh\n"
        assert (repo.root / "notes.txt").read_text() == "new text\n"
        assert "return 99" in (repo.root / "a.demo").read_text()

        # Single undo_batch restores/unlinks all 3 files atomically
        j = repo.open_journal()
        try:
            u = journal.undo_batch(j, repo.root, ok["batch_id"], store=repo.store, pack_registry=reg)
            assert u.ok is True
        finally:
            journal.close_journal(j)
        assert not (repo.root / "created.txt").exists()
        assert (repo.root / "notes.txt").read_text() == "old text\n"
        assert "return 1" in (repo.root / "a.demo").read_text()
    finally:
        repo.close()


def test_commit_rollback_and_rollback_failed_preserves_uncommitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"a.txt": "A1\n", "b.txt": "B1\n"}, reg)
    try:
        real_write = journal.atomic_write

        # Fail on 2nd write -> rolls back 1st file + deletes uncommitted batch
        calls = 0

        def fail_second(path: Path, data: bytes, *, root: Path | None = None) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("disk full")
            real_write(path, data, root=root)

        monkeypatch.setattr(journal, "atomic_write", fail_second)
        res = tx.apply_batch(
            repo,
            [
                {"op": "text_edit", "path": "a.txt", "find": "A1", "replace": "A2"},
                {"op": "text_edit", "path": "b.txt", "find": "B1", "replace": "B2"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "write_failed"
        assert (repo.root / "a.txt").read_text() == "A1\n"
        assert (repo.root / "b.txt").read_text() == "B1\n"

        # Fail on 2nd write AND fail on rollback -> rollback_failed, uncommitted rows preserved
        calls = 0

        def fail_second_and_rollback(
            path: Path, data: bytes, *, root: Path | None = None
        ) -> None:
            nonlocal calls
            calls += 1
            if calls >= 2:
                raise OSError("I/O error")
            real_write(path, data, root=root)

        monkeypatch.setattr(journal, "atomic_write", fail_second_and_rollback)
        res2 = tx.apply_batch(
            repo,
            [
                {"op": "text_edit", "path": "a.txt", "find": "A1", "replace": "A2"},
                {"op": "text_edit", "path": "b.txt", "find": "B1", "replace": "B2"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert res2["ok"] is False and res2["error"]["code"] == "rollback_failed"
        assert res2["error"]["batch_id"]
        assert res2["error"]["failed_paths"]

        # Restore atomic_write and confirm recover_on_activate rolls back preserved uncommitted batch
        monkeypatch.setattr(journal, "atomic_write", real_write)
        rec = journal.recover_on_activate(repo.journal_path, repo.root, store=repo.store, pack_registry=reg)
        assert rec["recovered"] >= 1
        assert (repo.root / "a.txt").read_text() == "A1\n"
    finally:
        repo.close()


def test_commit_refuses_path_with_pending_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "A1\n", "b.demo": "B1\n"}, reg)
    try:
        real_write = journal.atomic_write
        calls = 0

        def fail_second_and_rollback(path, data, *, root=None):
            nonlocal calls
            calls += 1
            if calls >= 2:
                raise OSError("injected I/O error")
            real_write(path, data, root=root)

        monkeypatch.setattr(journal, "atomic_write", fail_second_and_rollback)
        first = tx.apply_batch(
            repo,
            [
                {"op": "text_edit", "path": "a.demo", "find": "A1", "replace": "A2"},
                {"op": "text_edit", "path": "b.demo", "find": "B1", "replace": "B2"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert first["ok"] is False and first["error"]["code"] == "rollback_failed"
        monkeypatch.setattr(journal, "atomic_write", real_write)
        # The first write landed; refresh the index so planning passes the
        # freshness gate and the pending-row write block is what refuses.
        zindexer.index_paths(repo.root, repo.store, ["a.demo"], pack_registry=reg)
        blocked = tx.apply_batch(
            repo,
            [{"op": "text_edit", "path": "a.demo", "find": "A2", "replace": "A3"}],
            apply=True,
            pack_registry=reg,
        )
        assert blocked["ok"] is False and blocked["error"]["code"] == "recovery_required"
        assert blocked["error"]["batch_id"] == first["error"]["batch_id"]
        assert blocked["error"]["paths"] == ["a.demo"]
        assert (repo.root / "a.demo").read_text() == "A2\n"
    finally:
        repo.close()


def test_external_edit_to_later_target_mid_batch_refuses_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "A1\n", "b.demo": "B1\n"}, reg)
    try:
        real_write = journal.atomic_write
        calls = 0

        def mutate_second_after_first(path, data, *, root=None):
            nonlocal calls
            calls += 1
            real_write(path, data, root=root)
            if calls == 1:
                (repo.root / "b.demo").write_text("B1-external\n")

        monkeypatch.setattr(journal, "atomic_write", mutate_second_after_first)
        res = tx.apply_batch(
            repo,
            [
                {"op": "text_edit", "path": "a.demo", "find": "A1", "replace": "A2"},
                {"op": "text_edit", "path": "b.demo", "find": "B1", "replace": "B2"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "stale_revision"
        assert res["error"]["path"] == "b.demo"
        assert (repo.root / "a.demo").read_text() == "A1\n"
        assert (repo.root / "b.demo").read_text() == "B1-external\n"
        monkeypatch.setattr(journal, "atomic_write", real_write)
        j = repo.open_journal()
        try:
            assert journal.pending_rows_for_paths(j, ["a.demo", "b.demo"]) == []
        finally:
            journal.close_journal(j)
    finally:
        repo.close()


def test_commit_write_refuses_parent_swapped_after_planning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"sub/file.txt": "old\n"}, reg)
    try:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "file.txt").write_bytes(b"old\n")
        real_record = journal.record_batch

        def swap_then_record(j, batch_id, entries, **kwargs):
            sub = repo.root / "sub"
            sub.rename(repo.root / "sub-real")
            sub.symlink_to(outside, target_is_directory=True)
            return real_record(j, batch_id, entries, **kwargs)

        monkeypatch.setattr(journal, "record_batch", swap_then_record)
        res = tx.apply_batch(
            repo,
            [{"op": "text_edit", "path": "sub/file.txt", "find": "old", "replace": "new"}],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "outside_active_root"
        assert (outside / "file.txt").read_bytes() == b"old\n"
        assert (repo.root / "sub-real" / "file.txt").read_bytes() == b"old\n"
    finally:
        repo.close()


def test_commit_rollback_refuses_parent_swapped_mid_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"sub/a.txt": "A1\n", "b.txt": "B1\n"}, reg)
    try:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "a.txt").write_bytes(b"A1\n")
        real_write = journal.atomic_write
        calls = 0

        def swap_and_fail(path, data, *, root=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_write(path, data, root=root)
            sub = repo.root / "sub"
            sub.rename(repo.root / "sub-real")
            sub.symlink_to(outside, target_is_directory=True)
            raise OSError("injected failure")

        monkeypatch.setattr(journal, "atomic_write", swap_and_fail)
        res = tx.apply_batch(
            repo,
            [
                {"op": "text_edit", "path": "sub/a.txt", "find": "A1", "replace": "A2"},
                {"op": "text_edit", "path": "b.txt", "find": "B1", "replace": "B2"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "rollback_failed"
        assert (outside / "a.txt").read_bytes() == b"A1\n"
        # The first write landed before the swap; rollback refused to traverse
        # the escaping symlink, so the real directory still holds the new bytes.
        assert (repo.root / "sub-real" / "a.txt").read_bytes() == b"A2\n"
        assert (repo.root / "b.txt").read_text() == "B1\n"
    finally:
        repo.close()


# --- 4. Container checks (checks.py) + tx_commit check=True integration ----


class _FakeProcess:
    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        timeouts: int = 0,
    ) -> None:
        self.returncode: int | None = None
        self._final_code = returncode
        self._timeouts = timeouts
        self.stdout: BinaryIO = io.BytesIO(stdout)
        self.stderr: BinaryIO = io.BytesIO(stderr)

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if timeout is not None and self._timeouts > 0:
            self._timeouts -= 1
            raise subprocess.TimeoutExpired(["docker"], timeout)
        if self.returncode is None:
            self.returncode = self._final_code
        return self.returncode


class _FakeDocker(checks.Docker):
    def __init__(
        self,
        images: dict[str, dict[str, Any] | None],
        *,
        proc_factory=None,
        cpu_seq: list[int | None] | None = None,
        fail_call: Exception | None = None,
    ) -> None:
        self.images = dict(images)
        self.calls: list[tuple[tuple[str, ...], bytes | None]] = []
        self.started: list[tuple[list[str], bytes, dict[str, bytes]]] = []
        self._proc_factory = proc_factory
        self._cpu_seq = list(cpu_seq or [])
        self._fail_call = fail_call

    def call(self, *args: str, input: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        if self._fail_call is not None:
            raise self._fail_call
        self.calls.append((args, input))
        if args[:2] == ("image", "inspect"):
            tag = args[-1]
            info = self.images.get(tag)
            if info is None:
                return subprocess.CompletedProcess(["docker", *args], 1, b"", b"Error: No such image")
            return subprocess.CompletedProcess(["docker", *args], 0, json.dumps(info).encode(), b"")
        if args[:1] == ("pull",):
            tag = args[1]
            self.images[tag] = {"Id": "sha256:pulled", "RepoDigests": [f"{tag}@sha256:pulled"], "Config": {}}
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        if args[:1] == ("build",):
            tag = args[args.index("--tag") + 1]
            self.images[tag] = {"Id": "sha256:built", "RepoDigests": [], "Config": {}}
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        if args[:1] == ("kill",):
            return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")
        return subprocess.CompletedProcess(["docker", *args], 0, b"", b"")

    def start(self, args: list[str], stdin: BinaryIO) -> Any:
        manifest = stdin.read()
        mount_arg = args[args.index("--mount") + 1]
        src_dir = Path(next(p for p in mount_arg.split(",") if p.startswith("source=")).split("=", 1)[1])
        snapshot = {
            p.relative_to(src_dir).as_posix(): p.read_bytes()
            for p in src_dir.rglob("*")
            if p.is_file()
        }
        self.started.append((args, manifest, snapshot))
        return self._proc_factory() if self._proc_factory else _FakeProcess()

    def cpu_usage(self, name: str) -> int | None:
        return self._cpu_seq.pop(0) if self._cpu_seq else None


def test_refresh_images_zero_packs_and_pull_build_dedup():
    fail_docker = _FakeDocker({}, fail_call=AssertionError("docker should not be called"))
    assert checks.refresh_images(pack_registry=_empty_registry(), docker=fail_docker) == []
    assert checks.refresh_images(pack_registry=_registry(TxDemoPack(None)), docker=fail_docker) == []

    spec_pull = CheckSpec("demo/pull:1", ("chk",), (".demo",))
    spec_build = CheckSpec("demo/build:1", ("chk",), (".demo",), build="FROM scratch\n")

    class SecondPack(TxDemoPack):
        language_id = "txdemo2"
        extensions = (".demo2",)

    class ThirdPack(TxDemoPack):
        language_id = "txdemo3"
        extensions = (".demo3",)

    reg = _registry(TxDemoPack(spec_pull), SecondPack(spec_pull), ThirdPack(spec_build))
    docker = _FakeDocker({})
    refreshed = checks.refresh_images(pack_registry=reg, docker=docker)
    assert len(refreshed) == 2
    assert refreshed[0].image == "demo/pull:1" and refreshed[0].old_digest is None
    assert refreshed[0].new_digest == "demo/pull:1@sha256:pulled"
    assert refreshed[1].image == "demo/build:1" and refreshed[1].new_digest == "sha256:built"
    assert any(a[:1] == ("build",) and inp == b"FROM scratch\n" for a, inp in docker.calls)


def test_check_repo_isolation_overlay_diagnostics_and_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "a.demo").write_text("old\n", encoding="utf-8")

    spec = CheckSpec("demo:1", ("demo-chk", "--stdin"), (".demo",), parse_diagnostics=json_diagnostics)
    reg = _registry(TxDemoPack(spec))

    # Happy path with overlay + diagnostics + hardened flags
    diag_line = json.dumps({"path": "a.demo", "line": 1, "message": "ok note", "column": 2}) + "\n"
    docker = _FakeDocker(
        {"demo:1": {"Id": "sha256:img1", "RepoDigests": ["demo@sha256:abc"], "Config": {}}},
        proc_factory=lambda: _FakeProcess(returncode=0, stdout=diag_line.encode()),
    )
    res = checks.check_repo(repo_dir, files=["a.demo"], overlay={"a.demo": b"new\n"}, pack_registry=reg, docker=docker)
    assert res.ok is True
    assert res.digests == {"demo:1": "demo@sha256:abc"}
    assert len(res.checks) == 1 and res.checks[0].diagnostics[0].message == "ok note"
    args, manifest, snapshot = docker.started[0]
    assert "--network" in args and "none" in args
    assert "--read-only" in args and "--pull" in args and "never" in args
    assert "sha256:img1" in args and "demo:1" not in args
    assert manifest == b"/src/a.demo\0"
    assert snapshot == {"a.demo": b"new\n"}
    assert (repo_dir / "a.demo").read_text() == "old\n"  # disk untouched

    # Missing image refuses without pulling
    missing_docker = _FakeDocker({})
    miss = checks.check_repo(repo_dir, files=["a.demo"], pack_registry=reg, docker=missing_docker)
    assert miss.ok is False and "zhao images refresh" in (miss.checks[0].error or "")
    assert all(a[:2] == ("image", "inspect") for a, _ in missing_docker.calls)

    # Writable volumes refused
    vol_docker = _FakeDocker({"demo:1": {"Id": "sha256:v", "RepoDigests": [], "Config": {"Volumes": {"/data": {}}}}})
    vol = checks.check_repo(repo_dir, files=["a.demo"], pack_registry=reg, docker=vol_docker)
    assert vol.ok is False and "writable volumes" in (vol.checks[0].error or "")
    assert vol_docker.started == []

    # Docker unavailable -> structured ImageCheck error
    no_docker = _FakeDocker({}, fail_call=FileNotFoundError("docker"))
    unavail = checks.check_repo(repo_dir, files=["a.demo"], pack_registry=reg, docker=no_docker)
    assert unavail.ok is False and "Docker unavailable" in (unavail.checks[0].error or "")

    # Unsafe paths & symlinks refused
    os.symlink(repo_dir / "a.demo", repo_dir / "link.demo")
    for bad in ("../escape.demo", ".git/config.demo", "link.demo"):
        bad_res = checks.check_repo(repo_dir, files=[bad], pack_registry=reg, docker=docker)
        assert bad_res.ok is False and bad_res.error

    # CPU-idle watchdog kills only after CPU_IDLE_SECONDS of unchanged usage
    times = iter([0.0, 10.0, 20.0, 30.0, 160.0])
    monkeypatch.setattr(checks, "monotonic", lambda: next(times))
    proc = _FakeProcess(returncode=137, timeouts=5)
    wd_docker = _FakeDocker(
        {"demo:1": {"Id": "sha256:w", "RepoDigests": [], "Config": {}}},
        proc_factory=lambda: proc,
        cpu_seq=[10, 11, None, 11, 11],
    )
    wd = checks.check_repo(repo_dir, files=["a.demo"], pack_registry=reg, docker=wd_docker)
    assert wd.ok is False and wd.checks[0].exit_code == 137
    assert f"{checks.CPU_IDLE_SECONDS} s" in (wd.checks[0].error or "")

    # Tail-bounded output (>64 KiB)
    big = b"x" * (checks.OUTPUT_LIMIT + 500) + b"TAIL"
    tail_docker = _FakeDocker(
        {"demo:1": {"Id": "sha256:t", "RepoDigests": [], "Config": {}}},
        proc_factory=lambda: _FakeProcess(returncode=0, stdout=big, stderr=big),
    )
    tr = checks.check_repo(repo_dir, files=["a.demo"], pack_registry=reg, docker=tail_docker)
    assert len(tr.checks[0].stdout.encode()) == checks.OUTPUT_LIMIT
    assert tr.checks[0].stdout.endswith("TAIL")


def test_snapshot_preserves_executable_mode_including_overlays(tmp_path: Path):
    """Snapshot copies keep source mode bits so tracked helpers stay executable."""
    root = tmp_path / "repo"
    root.mkdir()
    script = root / "gradlew"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    data = root / "data.txt"
    data.write_text("old\n", encoding="utf-8")
    data.chmod(0o640)

    source = tmp_path / "source"
    source.mkdir()
    copied = checks._snapshot(root, source, ["gradlew", "data.txt"], {}, set())
    assert copied == {"gradlew", "data.txt"}
    assert stat.S_IMODE((source / "gradlew").stat().st_mode) == 0o755
    assert stat.S_IMODE((source / "data.txt").stat().st_mode) == 0o640

    overlay = tmp_path / "overlay"
    overlay.mkdir()
    checks._snapshot(
        root,
        overlay,
        ["gradlew"],
        {"gradlew": b"#!/bin/sh\necho changed\n"},
        set(),
    )
    assert (overlay / "gradlew").read_bytes() == b"#!/bin/sh\necho changed\n"
    assert stat.S_IMODE((overlay / "gradlew").stat().st_mode) == 0o755

    proposed_only = tmp_path / "proposed"
    proposed_only.mkdir()
    checks._snapshot(root, proposed_only, ["new.demo"], {"new.demo": b"new\n"}, set())
    assert stat.S_IMODE((proposed_only / "new.demo").stat().st_mode) & 0o111 == 0


def test_tx_apply_with_check_flag_refuses_and_commits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"notes.txt": "hello\n"}, reg)
    try:
        # Failing check aborts before disk/journal mutation
        monkeypatch.setattr(
            checks,
            "check_repo",
            lambda *a, **kw: checks.CheckResult(False, [checks.ImageCheck("img", "d1", 1, error="lint failed")]),
        )
        failed = tx.text_edit(repo, "notes.txt", "hello", "world", apply=True, check=True, pack_registry=reg)
        assert failed["ok"] is False and failed["error"]["code"] == "check_failed"
        assert failed["check"]["ok"] is False
        assert (repo.root / "notes.txt").read_text() == "hello\n"

        # Passing check commits and attaches check result
        monkeypatch.setattr(
            checks,
            "check_repo",
            lambda *a, **kw: checks.CheckResult(True, [checks.ImageCheck("img", "d1", 0)]),
        )
        ok = tx.text_edit(repo, "notes.txt", "hello", "world", apply=True, check=True, pack_registry=reg)
        assert ok["ok"] is True and ok["applied"] is True
        assert ok["check"]["ok"] is True
        assert (repo.root / "notes.txt").read_text() == "world\n"
    finally:
        repo.close()


def test_checked_apply_persists_image_digests_in_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = _empty_registry()
    repo = _activate(tmp_path, {"notes.txt": "hello\n"}, reg)
    try:
        monkeypatch.setattr(
            checks,
            "check_repo",
            lambda *a, **kw: checks.CheckResult(
                True, [checks.ImageCheck("img", "d1", 0)]
            ),
        )
        res = tx.text_edit(
            repo, "notes.txt", "hello", "world",
            apply=True, check=True, pack_registry=reg,
        )
        assert res["ok"] is True and res["applied"] is True
        j = repo.open_journal()
        try:
            peeked = journal.peek_batch(j, repo.root, res["batch_id"])
        finally:
            journal.close_journal(j)
        assert peeked.ok is True
        assert peeked.check is not None
        assert peeked.check["checks"][0]["digest"] == "d1"
    finally:
        repo.close()


def test_preview_with_check_runs_container_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    spec = CheckSpec("demo:1", ("demo-chk", "--stdin"), (".demo",))
    reg = _registry(TxDemoPack(spec))
    repo = _activate(tmp_path, {"a.demo": "def foo():\n    return 1\n"}, reg)
    docker = _FakeDocker(
        {"demo:1": {"Id": "sha256:img1", "RepoDigests": [], "Config": {}}},
        proc_factory=lambda: _FakeProcess(returncode=0),
    )
    real = checks.check_repo

    def pass_checks(*args: Any, **kwargs: Any):
        kwargs["docker"] = docker
        return real(*args, **kwargs)

    monkeypatch.setattr(checks, "check_repo", pass_checks)
    try:
        prev = tx.replace_body(
            repo,
            "a.demo",
            "foo",
            "return 2",
            apply=False,
            check=True,
            pack_registry=reg,
        )
        assert prev["ok"] is True and prev["applied"] is False
        assert prev["check"]["ok"] is True
        assert docker.started
        _args, _manifest, snapshot = docker.started[0]
        assert b"return 2" in snapshot["a.demo"]
        assert (repo.root / "a.demo").read_text() == "def foo():\n    return 1\n"

        failing = _FakeDocker(
            {"demo:1": {"Id": "sha256:img1", "RepoDigests": [], "Config": {}}},
            proc_factory=lambda: _FakeProcess(returncode=1, stderr=b"lint failed\n"),
        )

        def fail_checks(*args: Any, **kwargs: Any):
            kwargs["docker"] = failing
            return real(*args, **kwargs)

        monkeypatch.setattr(checks, "check_repo", fail_checks)
        bad = tx.replace_body(
            repo,
            "a.demo",
            "foo",
            "return 3",
            apply=False,
            check=True,
            pack_registry=reg,
        )
        assert bad["ok"] is False and bad["error"]["code"] == "check_failed"
        assert bad["check"]["ok"] is False
        assert (repo.root / "a.demo").read_text() == "def foo():\n    return 1\n"
    finally:
        repo.close()


def test_preview_refuses_stale_preimage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo():\n    return 1\n"}, reg)
    real = tx._apply_splices

    def mutate_after_planning(rel, source, splices):
        result = real(rel, source, splices)
        (repo.root / "a.demo").write_text(
            "def foo():\n    return 99\n", encoding="utf-8"
        )
        return result

    monkeypatch.setattr(tx, "_apply_splices", mutate_after_planning)
    try:
        res = tx.replace_body(
            repo, "a.demo", "foo", "return 2", apply=False, pack_registry=reg
        )
        assert res["ok"] is False and res["error"]["code"] == "stale_revision"
    finally:
        repo.close()


def test_planning_does_not_hold_writer_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Since #199 phase 5, planning runs in a read view; only the commit takes the writer lock.
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo():\n    return 1\n"}, reg)
    entered = threading.Event()
    release = threading.Event()
    real = tx._apply_splices

    def blocking_apply(rel, source, splices):
        entered.set()
        assert release.wait(timeout=5)
        return real(rel, source, splices)

    monkeypatch.setattr(tx, "_apply_splices", blocking_apply)
    acquired: list[bool] = []
    result: dict[str, Any] = {}

    def contender() -> None:
        got = repo.store.writer_lock.acquire(timeout=0.25)
        acquired.append(got)
        if got:
            repo.store.writer_lock.release()

    def run_tx() -> None:
        result.update(
            tx.replace_body(
                repo, "a.demo", "foo", "return 2", apply=False, pack_registry=reg
            )
        )

    try:
        worker = threading.Thread(target=run_tx)
        worker.start()
        assert entered.wait(timeout=5)
        rival = threading.Thread(target=contender)
        rival.start()
        rival.join(timeout=5)
        assert acquired == [True]
        release.set()
        worker.join(timeout=5)
        assert result["ok"] is True and result["applied"] is False
    finally:
        release.set()
        repo.close()


def test_post_landing_failures_are_structured_and_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo():\n    return 1\n"}, reg)
    j = repo.open_journal()
    jpath = j.path
    journal.close_journal(j)
    real_commit_batch = journal.commit_batch
    real_index_paths = zindexer.index_paths
    try:

        def boom_commit(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("commit boom")

        monkeypatch.setattr(journal, "commit_batch", boom_commit)
        failed = tx.text_edit(
            repo, "a.demo", "return 1", "return 2", apply=True, pack_registry=reg
        )
        assert failed["ok"] is False
        assert failed["error"]["code"] == "journal_commit_failed"
        assert failed["applied"] is True and failed["batch_id"]
        assert "return 2" in (repo.root / "a.demo").read_text()

        monkeypatch.setattr(journal, "commit_batch", real_commit_batch)
        summary = journal.recover_on_activate(
            jpath, repo.root, store=repo.store, pack_registry=reg
        )
        assert summary["recovered"] == 1
        assert "return 1" in (repo.root / "a.demo").read_text()

        def boom_index(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("index boom")

        monkeypatch.setattr(zindexer, "index_paths", boom_index)
        failed2 = tx.text_edit(
            repo, "a.demo", "return 1", "return 3", apply=True, pack_registry=reg
        )
        assert failed2["ok"] is False
        assert failed2["error"]["code"] == "reindex_failed"
        assert failed2["applied"] is True and failed2["batch_id"]
        assert "return 3" in (repo.root / "a.demo").read_text()

        monkeypatch.setattr(zindexer, "index_paths", real_index_paths)
        uj = repo.open_journal()
        try:
            undone = journal.undo_last(
                uj, repo.root, "a.demo", store=repo.store, pack_registry=reg
            )
            assert undone.ok is True
        finally:
            journal.close_journal(uj)
        assert "return 1" in (repo.root / "a.demo").read_text()
    finally:
        repo.close()


def test_file_diagnostics_adapter_smoke():
    diags = file_diagnostics("/src/a.demo:3:5: bad token\n")
    assert len(diags) == 1 and diags[0].path == "a.demo" and diags[0].line == 3 and diags[0].column == 5


# --- 5. Iteration 2 regression tests ---------------------------------------


def test_tx_inline_body_first_in_body_and_indented_replace_body(tmp_path: Path):
    """Inline first_in_body splits cleanly; replace_body preserves outer indent on inline defs."""
    reg = _registry(TxDemoPack())
    files = {
        "a.demo": "def foo(): return 1\n",
        "b.demo": "    def nested(): return 2\n",
    }
    repo = _activate(tmp_path, files, reg)
    try:
        ins = tx.insert_adjacent(repo, "a.demo", "foo", "first_in_body", "step = 0", apply=True, pack_registry=reg)
        assert ins["ok"] is True and ins["applied"] is True
        assert (repo.root / "a.demo").read_text() == "def foo():\n    step = 0\n    return 1\n"

        rep = tx.replace_body(repo, "b.demo", "nested", "x = 1\nreturn x", apply=True, pack_registry=reg)
        assert rep["ok"] is True and rep["applied"] is True
        assert (repo.root / "b.demo").read_text() == "    def nested():\n        x = 1\n        return x\n"
    finally:
        repo.close()


def test_tx_dedent_blank_line_no_trailing_spaces_and_recursive_delete(tmp_path: Path):
    """Whitespace-only lines wider than common indent emit no trailing spaces; dead recursive fn deletes cleanly."""
    reg = _registry(TxDemoPack())
    src = "def foo():\n    return 1\n\ndef fact():\n    call(fact)\n"
    repo = _activate(tmp_path, {"a.demo": src}, reg)
    try:
        rep = tx.replace_body(repo, "a.demo", "foo", "    a = 1\n      \n    return a", apply=True, pack_registry=reg)
        assert rep["ok"] is True and rep["applied"] is True
        assert (repo.root / "a.demo").read_text().startswith("def foo():\n    a = 1\n\n    return a\n")

        # Dead recursive function (only self-call) deletes cleanly with force=False
        dele = tx.delete(repo, "a.demo", "fact", force=False, apply=True, pack_registry=reg)
        assert dele["ok"] is True and dele["applied"] is True
        assert "def fact" not in (repo.root / "a.demo").read_text()
    finally:
        repo.close()


def test_tx_create_file_directory_and_batch_validation_regressions(tmp_path: Path):
    """Directory target with overwrite=True, bogus batch op on unclaimed file, and content=None return structured errors."""
    reg = _empty_registry()
    repo = _activate(tmp_path, {"notes.txt": "hi\n"}, reg)
    try:
        (repo.root / "mydir").mkdir()
        dir_err = tx.create_file(repo, "mydir", "oops", overwrite=True, apply=True, pack_registry=reg)
        assert dir_err["ok"] is False and dir_err["applied"] is False
        assert dir_err["error"]["code"] == "write_failed"

        bogus = tx.apply_batch(repo, [{"path": "notes.txt", "op": "bogus_op"}], apply=True, pack_registry=reg)
        assert bogus["ok"] is False and bogus["error"]["code"] == "unknown_target"

        bad_content = tx.apply_batch(
            repo, [{"path": "x.txt", "op": "create_file", "content": None}], apply=True, pack_registry=reg
        )
        assert bad_content["ok"] is False and bad_content["error"]["code"] == "unknown_target"
    finally:
        repo.close()


def test_batch_two_inserts_same_sibling_name_collide(tmp_path: Path):
    reg = _registry(TxDemoPack())
    src = "def foo():\n    return 1\n\ndef bar():\n    return 2\n"
    repo = _activate(tmp_path, {"a.demo": src}, reg)
    try:
        res = tx.apply_batch(
            repo,
            [
                {"op": "insert_adjacent", "path": "a.demo", "name_path": "foo",
                 "position": "after", "code": "def dup():\n    return 3\n"},
                {"op": "insert_adjacent", "path": "a.demo", "name_path": "bar",
                 "position": "after", "code": "def dup():\n    return 4\n"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "collision"
        assert "dup" not in (repo.root / "a.demo").read_text()
    finally:
        repo.close()


def test_batch_delete_plus_new_caller_refuses(tmp_path: Path):
    reg = _registry(TxDemoPack())
    files = {
        "a.demo": "def helper():\n    return 1\n\ndef keep():\n    return 0\n",
        "b.demo": "def main():\n    return 2\n",
    }
    repo = _activate(tmp_path, files, reg)
    try:
        res = tx.apply_batch(
            repo,
            [
                {"op": "delete", "path": "a.demo", "name_path": "helper"},
                {"op": "insert_adjacent", "path": "b.demo", "name_path": "main",
                 "position": "after", "code": "def extra():\n    call(helper)\n"},
            ],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "has_callers"
        assert "def helper" in (repo.root / "a.demo").read_text()
        assert "call(helper)" not in (repo.root / "b.demo").read_text()
    finally:
        repo.close()


def test_replace_inline_body_multiline_expands_to_block(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo(): return 1\n"}, reg)
    try:
        res = tx.replace_body(
            repo, "a.demo", "foo", "x = 1\nreturn x", apply=True, pack_registry=reg
        )
        assert res["ok"] is True and res["applied"] is True
        assert (repo.root / "a.demo").read_text() == "def foo():\n    x = 1\n    return x\n"
    finally:
        repo.close()


def test_insert_last_in_inline_body_expands(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo(): return 1\n"}, reg)
    try:
        res = tx.insert_adjacent(
            repo, "a.demo", "foo", "last_in_body", "done = 1",
            apply=True, pack_registry=reg,
        )
        assert res["ok"] is True and res["applied"] is True
        assert (repo.root / "a.demo").read_text() == (
            "def foo():\n    return 1\n    done = 1\n"
        )
    finally:
        repo.close()


def test_insert_first_in_inline_body_expands(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo(): return 1\n"}, reg)
    try:
        res = tx.insert_adjacent(
            repo, "a.demo", "foo", "first_in_body", "step = 0",
            apply=True, pack_registry=reg,
        )
        assert res["ok"] is True and res["applied"] is True
        assert (repo.root / "a.demo").read_text() == (
            "def foo():\n    step = 0\n    return 1\n"
        )
    finally:
        repo.close()


def test_batch_null_replace_refused_not_coerced(tmp_path: Path):
    reg = _registry(TxDemoPack())
    original = "def foo(): return 1\n"
    repo = _activate(tmp_path, {"a.demo": original}, reg)
    try:
        res = tx.apply_batch(
            repo,
            [{"op": "text_edit", "path": "a.demo", "find": "return 1",
              "replace": None}],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "invalid_input"
        assert res["error"]["field"] == "replace"
        content = (repo.root / "a.demo").read_text()
        assert content == original
        assert "None" not in content
    finally:
        repo.close()


def test_batch_non_string_path_refused(tmp_path: Path):
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo(): return 1\n"}, reg)
    try:
        res = tx.apply_batch(
            repo,
            [{"op": "text_edit", "path": 123, "find": "return 1",
              "replace": "return 2"}],
            apply=True,
            pack_registry=reg,
        )
        assert res["ok"] is False and res["error"]["code"] == "invalid_input"
        assert res["error"]["field"] == "path"
        assert "return 1" in (repo.root / "a.demo").read_text()
    finally:
        repo.close()


def test_check_repo_watchdog_fires_with_missing_cpu_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A container that never reports CPU usage still trips the idle watchdog."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "a.demo").write_text("old\n", encoding="utf-8")
    spec = CheckSpec("demo:1", ("demo-chk", "--stdin"), (".demo",))
    reg = _registry(TxDemoPack(spec))
    times = iter([0.0, 50.0, 100.0, 121.0])
    monkeypatch.setattr(checks, "monotonic", lambda: next(times))
    proc = _FakeProcess(returncode=137, timeouts=4)
    docker = _FakeDocker(
        {"demo:1": {"Id": "sha256:w", "RepoDigests": [], "Config": {}}},
        proc_factory=lambda: proc,
        cpu_seq=[None, None, None],
    )
    res = checks.check_repo(repo_dir, files=["a.demo"], pack_registry=reg, docker=docker)
    assert res.ok is False and res.checks[0].exit_code == 137
    assert f"{checks.CPU_IDLE_SECONDS} s" in (res.checks[0].error or "")


def test_collect_syntax_errors_iterative_deep_tree():
    """Deep trees must not raise RecursionError and errors keep document order."""
    leaf = SimpleNamespace(
        type="ERROR", start_byte=7, end_byte=9, is_missing=False, children=[]
    )
    node = leaf
    for _ in range(10_000):
        node = SimpleNamespace(
            type="expression", start_byte=0, end_byte=9,
            is_missing=False, children=[node],
        )
    out: list[dict[str, Any]] = []
    tx_commit._collect_syntax_errors(node, out)
    assert out == [{"start_byte": 7, "end_byte": 9, "type": "ERROR"}]

    left = SimpleNamespace(
        type="ERROR", start_byte=1, end_byte=2, is_missing=False, children=[]
    )
    right = SimpleNamespace(
        type="ERROR", start_byte=3, end_byte=4, is_missing=False, children=[]
    )
    root = SimpleNamespace(
        type="program", start_byte=0, end_byte=5,
        is_missing=False, children=[left, right],
    )
    order: list[dict[str, Any]] = []
    tx_commit._collect_syntax_errors(root, order)
    assert [entry["start_byte"] for entry in order] == [1, 3]


def test_unified_diff_binary_change_not_empty():
    """Non-UTF-8 byte changes must yield a visible marker, not an empty diff."""
    diff = tx_commit.unified_diff("blob.bin", b"\xff", b"\xfe")
    assert diff
    assert "Binary files a/blob.bin and b/blob.bin differ" in diff
    assert tx_commit.bytes_changed(b"\xff", b"\xfe") == 1


def test_bytes_changed_large_repeated_input_bounded(monkeypatch):
    """Huge changed spans must not construct a quadratic SequenceMatcher."""
    calls = {"n": 0}
    real = tx_commit.difflib.SequenceMatcher

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(tx_commit.difflib, "SequenceMatcher", counting)
    old = b"a" * 1_200_000
    new = b"b" * 1_200_000
    assert tx_commit.bytes_changed(old, new) == len(old)
    assert calls["n"] == 0
    summary = tx_commit.unified_diff("big.bin", old, new)
    assert "differ (" in summary
    assert calls["n"] == 0


def test_commit_pokes_a_configured_embed_worker(tmp_path: Path):
    """An applied edit must wake the background worker instead of waiting for reindex (Q2/C1)."""
    repo = _activate(tmp_path, {"README.md": "hello\n"}, _empty_registry())

    class _Worker:
        pokes = 0

        def poke(self) -> None:
            self.pokes += 1

    worker = _Worker()
    repo.embed = worker  # type: ignore[assignment]
    try:
        tx.create_file(repo, "sub/new.txt", "line\n", apply=True, pack_registry=_empty_registry())
        assert worker.pokes == 1
    finally:
        repo.embed = None
        repo.close()


def test_trail_packs_staged_bytes_from_an_overlay(tmp_path: Path):
    """Trail with a tx overlay slices the staged symbol, not the committed offsets (Q6)."""
    reg = _registry(TxDemoPack())
    repo = _activate(tmp_path, {"a.demo": "def foo():\n    return 1\n"}, reg)
    try:
        staged = b"def foo():\n    x = 1\n    return 42  # staged body\n"
        res = trail.trail(
            repo, "foo", budget=1000, names=["foo"], overlay={"a.demo": staged},
            pack_registry=reg,
        )
        assert "staged body" in res["trail"]
        assert "return 1" not in res["trail"]
        assert [item["name_path"] for item in res["items"]] == ["foo"]
        assert res["items"][0]["overlay"] is True
    finally:
        repo.close()

