"""Bug 0386dbb: insert_adjacent must accept the exact Elixir function
address that inspect returns (name_path ``Mod/fun/arity``).

The refusal came from the snippet gate in write_ops._insert_adjacent_on: a
bare code snippet carries no enclosing defmodule, the Elixir walk emitted no
symbol for a module-less def, and an empty snippet extraction was refused as
unknown_target — even though the target itself resolves fine (replace_body
and delete on the very same name_path work). The collision scope must also
drop the arity segment: a sibling of ``Demo.Excerpt/head/2`` lives in
``Demo.Excerpt``, so re-inserting that name+arity is a collision while a
different arity is not.

Hermetic fixtures, neutral module names, preserving the repro's shape: a
dotted module with @moduledoc/@doc/@spec above a ``do:`` one-liner and a
do-block sibling (positions before/after, bare and pre-indented snippets).
"""

import pytest

from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)
from zhao.packs import BODY_OK
from zhao.read import inspect_symbol, outline
from zhao.write import (
    apply_insert_adjacent,
    preview_batch,
    preview_insert_adjacent,
)

EXCERPT_EX = (
    b"defmodule Demo.Excerpt do\n"
    b'  @moduledoc "Take slices of text."\n'
    b"\n"
    b'  @doc "First n characters."\n'
    b"  @spec head(String.t(), pos_integer()) :: String.t()\n"
    b"  def head(text, n), do: String.slice(text, 0, n)\n"
    b"\n"
    b"  def tail(text, n) do\n"
    b"    String.slice(text, n, String.length(text))\n"
    b"  end\n"
    b"end\n"
)

PATHS_EX = (
    b"defmodule Demo.Paths do\n"
    b"  @max_links 64\n"
    b"\n"
    b"  def real_path(path), do: Path.expand(path)\n"
    b"end\n"
)

HEAD_LINE = b"  def head(text, n), do: String.slice(text, 0, n)\n"
TAIL_BLOCK_END = b"  end\nend\n"
REAL_PATH_LINE = b"  def real_path(path), do: Path.expand(path)\n"
CHAR_COUNT_SNIPPET = "def character_count(text), do: String.length(text)"
CHAR_COUNT_LINE = b"  def character_count(text), do: String.length(text)\n"


@pytest.fixture
def ex_repo(build_indexed_repo):
    return build_indexed_repo({"excerpt.ex": EXCERPT_EX, "paths.ex": PATHS_EX})


# --- premise: inspect returns the exact address ------------------------------


def test_inspect_returns_the_function_address_the_repro_pins(ex_repo):
    """The repro's premise: the name_path/offsets ARE inspectable."""
    sym = inspect_symbol(ex_repo, "Demo.Excerpt/head/2", "excerpt.ex")

    assert sym is not None
    assert sym["kind"] == "function"
    assert sym["body_status"] == BODY_OK
    line_start = EXCERPT_EX.index(HEAD_LINE)
    assert sym["start_byte"] == line_start + 2  # the def call starts after "  "
    assert sym["end_byte"] == line_start + len(HEAD_LINE) - 1
    body = EXCERPT_EX[sym["body_start"] : sym["body_end"]]
    assert body == b"String.slice(text, 0, n)"


# --- repro 1: after, bare do:-form snippet -----------------------------------


def test_insert_after_do_colon_def_accepts_inspected_address(ex_repo):
    target = ex_repo.root / "excerpt.ex"
    pre = target.read_bytes()

    res = preview_insert_adjacent(
        ex_repo, "excerpt.ex", "Demo.Excerpt/head/2", "after", CHAR_COUNT_SNIPPET
    )

    assert res.ok is True, res.error_code
    # new sibling at the module indentation, one blank line below the target
    assert res.new_source == EXCERPT_EX.replace(
        HEAD_LINE, HEAD_LINE + b"\n" + CHAR_COUNT_LINE
    )
    # the @doc/@spec pair for head/2 is untouched
    assert (
        b'  @doc "First n characters."\n'
        b"  @spec head(String.t(), pos_integer()) :: String.t()\n" + HEAD_LINE
    ) in res.new_source
    assert res.validation.ok is True
    assert res.bytes_changed > 0
    assert target.read_bytes() == pre  # preview never mutates


# --- repro 2: before, pre-indented snippet (and a do-block target) -----------


def test_insert_before_indented_snippet_accepts_inspected_address(ex_repo):
    target = ex_repo.root / "paths.ex"
    pre = target.read_bytes()

    res = preview_insert_adjacent(
        ex_repo,
        "paths.ex",
        "Demo.Paths/real_path/1",
        "before",
        "  def max_symlinks, do: @max_links",  # explicitly indented snippet
    )

    assert res.ok is True, res.error_code
    assert res.new_source == PATHS_EX.replace(
        REAL_PATH_LINE, b"  def max_symlinks, do: @max_links\n\n" + REAL_PATH_LINE
    )
    assert res.validation.ok is True
    assert target.read_bytes() == pre


def test_insert_after_do_block_def_accepts_inspected_address(ex_repo):
    res = preview_insert_adjacent(
        ex_repo, "excerpt.ex", "Demo.Excerpt/tail/2", "after",
        "def last(text), do: String.slice(text, -1, 1)",
    )

    assert res.ok is True, res.error_code
    assert res.new_source == EXCERPT_EX.replace(
        TAIL_BLOCK_END,
        b"  end\n\n  def last(text), do: String.slice(text, -1, 1)\nend\n",
    )
    assert res.validation.ok is True


# --- the collision gate stays meaningful for arity-suffixed name_paths -------


def test_insert_snippet_colliding_with_module_sibling_refuses(ex_repo):
    target = ex_repo.root / "excerpt.ex"
    pre = target.read_bytes()

    res = preview_insert_adjacent(
        ex_repo, "excerpt.ex", "Demo.Excerpt/head/2", "after",
        "def head(text, n), do: String.downcase(text)",
    )

    assert res.ok is False
    assert res.error_code == "collision"  # Demo.Excerpt/head/2 already exists
    assert target.read_bytes() == pre


def test_insert_snippet_other_arity_is_not_a_collision(ex_repo):
    res = preview_insert_adjacent(
        ex_repo, "excerpt.ex", "Demo.Excerpt/head/2", "after",
        "def head(text), do: String.slice(text, 0, 1)",
    )

    assert res.ok is True, res.error_code
    assert res.new_source == EXCERPT_EX.replace(
        HEAD_LINE, HEAD_LINE + b"\n" + b"  def head(text), do: String.slice(text, 0, 1)\n"
    )


# --- the batch path shares the op core, so it fails (and must work) alike ----


def test_batch_insert_adjacent_accepts_inspected_address(ex_repo):
    res = preview_batch(ex_repo, "excerpt.ex", [{
        "op": "insert_adjacent",
        "name_path": "Demo.Excerpt/head/2",
        "position": "after",
        "code": CHAR_COUNT_SNIPPET,
    }])

    assert res.ok is True, res.error_code
    assert res.new_source == EXCERPT_EX.replace(
        HEAD_LINE, HEAD_LINE + b"\n" + CHAR_COUNT_LINE
    )


# --- apply: the sibling lands, reindexes, and stays addressable -------------


def test_apply_insert_sibling_lands_and_reindexes(ex_repo):
    target = ex_repo.root / "excerpt.ex"

    res = apply_insert_adjacent(
        ex_repo, "excerpt.ex", "Demo.Excerpt/head/2", "after", CHAR_COUNT_SNIPPET
    )

    assert res.applied is True
    assert target.read_bytes() == EXCERPT_EX.replace(
        HEAD_LINE, HEAD_LINE + b"\n" + CHAR_COUNT_LINE
    )
    # ground truth (hermetic equivalent of compiling and calling): the new
    # sibling is addressable, and the decorated target survived intact.
    name_paths = {s["name_path"] for s in outline(ex_repo, "excerpt.ex")}
    assert "Demo.Excerpt/character_count/1" in name_paths
    sym = inspect_symbol(ex_repo, "Demo.Excerpt/head/2", "excerpt.ex")
    assert sym is not None and sym["body_status"] == BODY_OK
