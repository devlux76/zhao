"""Elixir attribute ranges and the structural edits that use them.

Bug b9a3f8b: attributes were keyed by (module, name) and merged like
multi-clause functions, so three separated ``@tag`` lines became ONE symbol
spanning the tests between them; deleting that name_path previewed
``ok: true`` and would have removed unrelated tests. Each occurrence is now
its own symbol/range, and a repeated name_path refuses every structural op
as ``ambiguous_target`` with all candidates.
"""

from dataclasses import replace

import pytest

from zhao.graph import init_schema, replace_file
from zhao.indexer import index_repo
from zhao.packs import get_pack
from zhao.read import outline, status
from zhao.write import (
    apply_delete,
    file_revision,
    preview_batch,
    preview_delete,
    preview_insert_adjacent,
    preview_replace_body,
)
from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)

PATH = "tagged_test.exs"
TARGET = "TaggedTest/@tag"
SOURCE = b"""defmodule TaggedTest do
  use ExUnit.Case
  @tag timeout: 100
  test "first", do: assert(true)
  def helper, do: :keep
  @tag timeout: 200
  test "second", do: assert(true)
  @tag timeout: 300
  test "third", do: assert(true)
end
"""
TAGS = [b"@tag timeout: 100", b"@tag timeout: 200", b"@tag timeout: 300"]
RANGES = [[SOURCE.index(tag), SOURCE.index(tag) + len(tag)] for tag in TAGS]
NEIGHBOURS = (b'def helper, do: :keep', b'test "first", do: assert(true)')


def test_outline_keeps_exact_ranges_for_each_tag(build_indexed_repo):
    repo = build_indexed_repo({PATH: SOURCE})
    tags = [s for s in outline(repo, PATH) if s["name_path"] == TARGET]
    assert [[s["start_byte"], s["end_byte"]] for s in tags] == RANGES
    assert [SOURCE[s["body_start"]:s["body_end"]] for s in tags] == [
        b"timeout: 100", b"timeout: 200", b"timeout: 300"
    ]
    # No occurrence range may cover any intervening definition or test.
    for start, end in RANGES:
        assert not any(SOURCE.find(n, start, end) != -1 for n in NEIGHBOURS)


def test_reassigned_custom_attribute_keeps_each_value_range(build_indexed_repo):
    source = b"""defmodule Custom do
  @value [
    1,
    2
  ]
  def first, do: @value
  @value :second
  def second, do: @value
end
"""
    repo = build_indexed_repo({"custom.ex": source})
    attrs = [s for s in outline(repo, "custom.ex") if s["name_path"] == "Custom/@value"]
    assert [source[s["start_byte"]:s["end_byte"]] for s in attrs] == [
        b"@value [\n    1,\n    2\n  ]", b"@value :second"
    ]
    assert [source[s["body_start"]:s["body_end"]] for s in attrs] == [
        b"[\n    1,\n    2\n  ]", b":second"
    ]


def _repeated_preview(repo, which):
    if which == "delete":
        return preview_delete(repo, PATH, TARGET)
    if which == "replace":
        return preview_replace_body(repo, PATH, TARGET, "timeout: 500")
    if which == "insert":
        return preview_insert_adjacent(
            repo, PATH, TARGET, "after", "def extra, do: :ok\n"
        )
    assert which == "batch"
    return preview_batch(repo, PATH, [{"op": "delete", "name_path": TARGET}])


@pytest.mark.parametrize("which", ["delete", "replace", "insert", "batch"])
def test_repeated_tag_edit_lists_every_site(build_indexed_repo, which):
    repo = build_indexed_repo({PATH: SOURCE})
    result = _repeated_preview(repo, which)
    assert result.new_source == SOURCE  # never the enclosed tests or def
    assert not result.ok
    assert result.error_code == "ambiguous_target"
    assert result.candidates == [
        {"path": PATH, "name_path": TARGET, "range": bounds} for bounds in RANGES
    ]


def test_apply_delete_repeated_tag_keeps_whole_file(build_indexed_repo):
    repo = build_indexed_repo({PATH: SOURCE})
    result = apply_delete(repo, PATH, TARGET)
    assert (repo.root / PATH).read_bytes() == SOURCE
    assert not result.applied
    assert result.error_code == "ambiguous_target"


def test_delete_single_inline_attribute_refuses_shared_line(build_indexed_repo):
    """Issue #43 write safety: a line carrying another form is not swept."""
    source = b"defmodule Inline do; @custom :value; def helper, do: :keep\nend\n"
    repo = build_indexed_repo({"inline.ex": source})
    result = preview_delete(repo, "inline.ex", "Inline/@custom")
    assert not result.ok
    assert result.error_code == "ambiguous_target"
    assert result.new_source == source
    assert (repo.root / "inline.ex").read_bytes() == source


def test_delete_standalone_attribute_keeps_neighbours(build_indexed_repo):
    source = (
        b"defmodule Neighbours do\n"
        b"  def before_it(x), do: x\n"
        b"  @value 1\n"
        b"  def after_it(x), do: x\n"
        b"end\n"
    )
    repo = build_indexed_repo({"neighbours.ex": source})
    result = preview_delete(repo, "neighbours.ex", "Neighbours/@value")
    assert result.ok, result.error_code
    assert result.new_source == source.replace(b"  @value 1\n", b"")
    assert (repo.root / "neighbours.ex").read_bytes() == source


def test_attached_metadata_stays_outside_function_edit_ranges(build_indexed_repo):
    source = b'''defmodule WithMetadata do
  @moduledoc "Module documentation"
  @behaviour Access
  @doc "Fetches a value"
  @spec fetch(map(), term()) :: {:ok, term()} | :error
  @impl true
  def fetch(data, key), do: Map.fetch(data, key)
  @doc "Updates a value"
  @spec pop(map(), term()) :: {term(), map()}
  @impl true
  def pop(data, key), do: Map.pop(data, key)
end
'''
    path = "metadata.ex"
    repo = build_indexed_repo({path: source})
    assert [s["name_path"] for s in outline(repo, path)] == [
        "WithMetadata", "WithMetadata/fetch/2", "WithMetadata/pop/2"
    ]
    result = preview_replace_body(repo, path, "WithMetadata/fetch/2", ":error")
    assert result.ok, result.error_code
    assert result.new_source == source.replace(b"Map.fetch(data, key)", b":error")


def test_describe_block_attribute_occurrences(build_indexed_repo):
    """ExUnit ``@describetag`` repeats per describe block; ``@moduletag`` and
    ``@tag`` stay single and deletable, exactly one line each."""
    source = b'''defmodule DescribedTest do
  use ExUnit.Case
  @moduletag :slow
  describe "a" do
    @describetag :db
    @tag :x
    test "one", do: assert(true)
  end
  describe "b" do
    @describetag :db
    test "two", do: assert(true)
  end
end
'''
    path = "described_test.exs"
    repo = build_indexed_repo({path: source})
    attrs = [s for s in outline(repo, path) if s["kind"] == "attribute"]
    assert [source[s["start_byte"]:s["end_byte"]] for s in attrs] == [
        b"@moduletag :slow", b"@describetag :db", b"@tag :x", b"@describetag :db"
    ]
    refused = preview_delete(repo, path, "DescribedTest/@describetag")
    assert refused.error_code == "ambiguous_target"
    assert refused.new_source == source
    for name, line in [
        ("@moduletag", b"  @moduletag :slow\n"),
        ("@tag", b"    @tag :x\n"),
    ]:
        result = preview_delete(repo, path, f"DescribedTest/{name}")
        assert result.ok, result.error_code
        assert result.new_source == source.replace(line, b"", 1)


def test_legacy_merged_tag_range_is_invalidated(build_indexed_repo):
    """An index written by the merged extractor (stamp 5) reopens stale: no
    write touches the old range, the first index re-extracts, a reopen is a
    no-op. The stamp, not a new table, drives the invalidation."""
    repo = build_indexed_repo({PATH: SOURCE})
    pack = get_pack("elixir")
    symbols, refs, imports = pack.extract(pack.parse(SOURCE), SOURCE)
    tags = [s for s in symbols if s.name_path == TARGET]
    merged = replace(tags[0], end_byte=RANGES[-1][1],
                     body_start=SOURCE.index(b"timeout: 300"), body_end=RANGES[-1][1])
    legacy = [s for s in symbols if s.name_path != TARGET] + [merged]
    replace_file(repo.graph, PATH, "elixir", file_revision(repo, PATH),
                 (repo.root / PATH).stat().st_mtime_ns, legacy, refs, imports,
                 lambda *_: None)
    repo.graph.conn.execute(
        "MATCH (m:Meta {k: 'elixir_extract'}) SET m.v = '5'"
    )

    init_schema(repo.graph)
    assert status(repo)["stale"] == [PATH]
    assert preview_delete(repo, PATH, TARGET).error_code == "stale_revision"
    assert (repo.root / PATH).read_bytes() == SOURCE
    assert index_repo(repo.root, repo.graph).indexed == 1
    assert preview_delete(repo, PATH, TARGET).error_code == "ambiguous_target"
    init_schema(repo.graph)
    assert status(repo)["stale"] == []
    assert index_repo(repo.root, repo.graph).skipped == 1
