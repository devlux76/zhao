"""Repeated defmodule definitions keep each block's symbols and ranges."""

from dataclasses import replace

import pytest

from zhao.graph import _rows, init_schema, replace_file
from zhao.indexer import index_repo
from zhao.packs import get_pack
from zhao.read import status, uses, where
from zhao.rename import preview_rename
from zhao.write import file_revision, preview_replace_body
from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)

BLOCK1 = (
    b"defmodule Foo do\n"
    b"  def a(x), do: x\n"
    b"  def ident(y), do: __MODULE__\n"
    b"end\n"
)
BLOCK2 = (
    b"defmodule Foo do\n"
    b"  def a(z), do: z * 2\n"
    b"  def b(w), do: w\n"
    b"end\n"
)
REOPEN_EX = BLOCK1 + BLOCK2

SOLO_EX = b"# comment\n" + (
    b"defmodule Solo do\n"
    b"  def ident(y), do: __MODULE__\n"
    b"end\n"
)

# (start, end) of each defmodule block: end excludes the trailing newline.
R1 = (0, len(BLOCK1) - 1)
R2 = (len(BLOCK1), len(REOPEN_EX) - 1)
CLAUSES = (b"def a(x), do: x", b"def a(z), do: z * 2")
FUNCTION_RANGES = [(REOPEN_EX.index(clause), REOPEN_EX.index(clause) + len(clause))
                   for clause in CLAUSES]


def _extract(source: bytes):
    pack = get_pack("elixir")
    return pack.extract(pack.parse(source), source)


def _by_name(symbols, name_path):
    return [s for s in symbols if s.name_path == name_path]


def test_reopen_keeps_two_raw_module_symbols():
    """Pack level: duplicates are KEPT (one symbol per defmodule block),
    exactly like the Python/TS/Go packs keep duplicate definitions."""
    symbols, _, _ = _extract(REOPEN_EX)
    mods = _by_name(symbols, "Foo")

    assert len(mods) == 2
    assert {m.kind for m in mods} == {"module"}
    assert [(m.start_byte, m.end_byte) for m in mods] == [R1, R2]
    assert REOPEN_EX[mods[0].start_byte : mods[0].end_byte] == BLOCK1.rstrip(b"\n")
    assert REOPEN_EX[mods[1].start_byte : mods[1].end_byte] == BLOCK2.rstrip(b"\n")


def test_function_ranges_stay_in_their_module_blocks():
    symbols, _, _ = _extract(REOPEN_EX)
    clauses = _by_name(symbols, "Foo/a/1")
    assert [(s.start_byte, s.end_byte) for s in clauses] == FUNCTION_RANGES
    assert [REOPEN_EX[s.body_start:s.body_end] for s in clauses] == [b"x", b"z * 2"]
    assert len(_by_name(symbols, "Foo/b/1")) == 1  # block-2-only clause set


def test_attribute_ranges_stay_in_their_module_blocks():
    source = b"defmodule Foo do\n  @value 1\nend\ndefmodule Foo do\n  @value 2\nend\n"
    symbols, _, _ = _extract(source)
    attrs = _by_name(symbols, "Foo/@value")
    assert [source[s.start_byte:s.end_byte] for s in attrs] == [b"@value 1", b"@value 2"]
    assert [source[s.body_start:s.body_end] for s in attrs] == [b"1", b"2"]


@pytest.mark.parametrize(("preview", "arg"), [(preview_replace_body, "123"), (preview_rename, "c")])
def test_duplicate_function_refuses_with_both_candidates(build_indexed_repo, preview, arg):
    repo = build_indexed_repo({"foo.ex": REOPEN_EX})
    result = preview(repo, "foo.ex", "Foo/a/1", arg)
    assert result.ok is False
    assert result.error_code == "ambiguous_target"
    assert result.candidates == [
        {"path": "foo.ex", "name_path": "Foo/a/1", "range": list(bounds)}
        for bounds in FUNCTION_RANGES
    ]
    assert (repo.root / "foo.ex").read_bytes() == REOPEN_EX


def test_legacy_cross_module_range_is_invalidated(build_indexed_repo):
    repo = build_indexed_repo({"foo.ex": REOPEN_EX})
    symbols, refs, imports = _extract(REOPEN_EX)
    first, last = _by_name(symbols, "Foo/a/1")
    merged = replace(first, end_byte=last.end_byte, body_end=last.body_end)
    legacy = [s for s in symbols if s.name_path != first.name_path] + [merged]
    revision = file_revision(repo, "foo.ex")
    replace_file(repo.graph, "foo.ex", "elixir", revision,
                 (repo.root / "foo.ex").stat().st_mtime_ns,
                 legacy, refs, imports, lambda *_: None)

    init_schema(repo.graph)
    assert status(repo)["stale"] == ["foo.ex"]
    assert preview_replace_body(repo, "foo.ex", "Foo/a/1", "123").error_code == "stale_revision"
    assert index_repo(repo.root, repo.graph).indexed == 1
    assert status(repo)["stale"] == []
    assert preview_replace_body(repo, "foo.ex", "Foo/a/1", "123").error_code == "ambiguous_target"


def test_rename_reopened_module_refuses_ambiguous_with_candidates(build_indexed_repo):
    """The decided behavior (bug c749e95): module-level rename refuses as
    ambiguous with BOTH block candidates — the twin-pin convention
    (tests/m3/test_rename.py::test_ambiguous_target_candidates)."""
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-rename")
    pre = (repo.root / "foo.ex").read_bytes()

    p = preview_rename(repo, path="foo.ex", name_path="Foo", new_name="Renamed")

    assert p.ok is False
    assert p.error_code == "ambiguous_target"  # I2: never silently pick
    assert {tuple(c["range"]) for c in p.candidates} == {R1, R2}
    for c in p.candidates:
        assert c["path"] == "foo.ex" and c["name_path"] == "Foo"
    assert (repo.root / "foo.ex").read_bytes() == pre  # zero mutation


def test_replace_body_reopened_module_refuses_ambiguous(build_indexed_repo):
    """Same gate for the M3 structural ops (write._structural_gate),
    mirroring tests/m2/test_write_preview.py::test_ambiguous_target_candidates."""
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-body")
    pre = (repo.root / "foo.ex").read_bytes()

    res = preview_replace_body(repo, "foo.ex", "Foo", "def c(q), do: q")

    assert res.ok is False
    assert res.error_code == "ambiguous_target"
    assert {tuple(c["range"]) for c in res.candidates} == {R1, R2}
    assert (repo.root / "foo.ex").read_bytes() == pre


def test_where_reports_both_module_records(build_indexed_repo):
    """The ambiguity is VISIBLE, not hidden: where lists both blocks."""
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-where")

    hits = [w for w in where(repo, "Foo") if w["name_path"] == "Foo"]

    assert {(h["start_byte"], h["end_byte"]) for h in hits} == {R1, R2}
    assert {h["kind"] for h in hits} == {"module"}


def test_module_name_refuses_resolution_in_reopen(build_indexed_repo):
    """Zero-FP consequence (unique symbol wins): refs targeting the module
    name refuse while it is duplicated — the __MODULE__ hop stays
    unresolved and the module records collect no USES."""
    repo = build_indexed_repo({"foo.ex": REOPEN_EX}, name="reopen-refusal")

    assert uses(repo, "Foo") == []
    unresolved = {
        (r[0], r[1])
        for r in _rows(
            repo.graph,
            "MATCH (r:Ref) WHERE r.resolved = false AND r.target_name = $t "
            "RETURN r.file, r.start_byte",
            {"t": "__MODULE__"},
        )
    }
    assert unresolved == {("foo.ex", BLOCK1.index(b"__MODULE__"))}


def test_single_module_record_resolves_module_name_ref(build_indexed_repo):
    """Contrast: with ONE defmodule block the same ref resolves — the
    refusal above is caused by the duplicate records, not by __MODULE__."""
    repo = build_indexed_repo({"solo.ex": SOLO_EX}, name="reopen-solo")

    assert {(h["file"], h["in_symbol"]) for h in uses(repo, "Solo")} == {
        ("solo.ex", "Solo/ident/1")
    }


DO_BLOCK_SOURCE = b"defmodule Blk do\n  def f(x) do\n    x\n  end\nend\n"


def test_pre_extraction_store_is_reindexed_once(build_indexed_repo):
    """Bug 914582b review: an index written before the Elixir body-range fix
    keeps old offsets under a matching content hash. Opening the store drops
    the Elixir hashes once (the extraction stamp is missing), and the next
    index re-extracts; a later open keeps the fresh index."""
    repo = build_indexed_repo({"blk.ex": DO_BLOCK_SOURCE}, name="reopen-stamp")
    assert status(repo)["stale"] == []

    repo.graph.conn.execute("MATCH (m:Meta) DELETE m")
    init_schema(repo.graph)
    assert status(repo)["stale"] == ["blk.ex"]
    assert index_repo(repo.root, repo.graph).indexed == 1
    assert status(repo)["stale"] == []

    init_schema(repo.graph)
    assert status(repo)["stale"] == []
    assert index_repo(repo.root, repo.graph).indexed == 0
