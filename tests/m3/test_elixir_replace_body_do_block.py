"""Bug 914582b: replace_body on an Elixir ``defp ... do ... end`` function whose
body is itself a ``case ... do ... end`` must accept the body as it stands
(a no-op) and accept a different valid body, with the def's line breaks and
indentation kept.

Shape mirrors mirai-agent-redux lib/mirai_redux/follow_through.ex
(MiraiRedux.FollowThrough/rows/3). Hermetic: tmp_path repo, no network.
"""

import pytest

from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)
from zhao.read import inspect_symbol, outline
from zhao.write import apply_replace_body, preview_replace_body

NAME_PATH = "FollowThrough/rows/3"

SOURCE = (
    b"defmodule FollowThrough do\n"
    b"  defp rows(store, sql, args) do\n"
    b"    case Store.query(store, sql, args) do\n"
    b"      {:ok, rows} -> rows\n"
    b"      _ -> []\n"
    b"    end\n"
    b"  end\n"
    b"end\n"
)

# The body as a caller types it: first line bare, continuation lines relative
# to the def's body column (the splice adds the indent back).
SAME_BODY = (
    "case Store.query(store, sql, args) do\n"
    "  {:ok, rows} -> rows\n"
    "  _ -> []\n"
    "end"
)

OTHER_BODY = (
    "case Store.query(store, sql, args) do\n"
    "  {:ok, rows} -> rows\n"
    "  {:error, _} -> []\n"
    "end"
)


@pytest.fixture
def ft_repo(build_indexed_repo):
    return build_indexed_repo({"follow_through.ex": SOURCE})


def test_unchanged_do_block_body_is_accepted_as_noop(ft_repo):
    preview = preview_replace_body(ft_repo, "follow_through.ex", NAME_PATH, SAME_BODY)

    assert preview.ok is True, preview.validation.errors
    assert preview.new_source == SOURCE
    assert preview.bytes_changed == 0


def test_different_valid_do_block_body_is_accepted(ft_repo):
    preview = preview_replace_body(ft_repo, "follow_through.ex", NAME_PATH, OTHER_BODY)

    assert preview.ok is True, preview.validation.errors
    expected = SOURCE.replace(b'      _ -> []\n', b'      {:error, _} -> []\n')
    assert preview.new_source == expected


# --- Codex review of c81b53a (bug 914582b) -----------------------------------
# An empty do-block, multi-clause functions and comment/separator trimming must
# never make replace_body splice over the def, a sibling def or a comment.

EMPTY_SOURCE = b"defmodule M do\n  def f(x) do\n  end\nend\n"
COMMENT_ONLY_SOURCE = b"defmodule M do\n  def f(x) do\n    # todo\n  end\nend\n"


@pytest.mark.parametrize("source", [EMPTY_SOURCE, COMMENT_ONLY_SOURCE])
def test_empty_do_block_refuses_and_never_replaces_the_def(build_indexed_repo, source):
    repo = build_indexed_repo({"m.ex": source})
    preview = preview_replace_body(repo, "m.ex", "M/f/1", ":new")

    assert preview.ok is False
    assert preview.error_code == "empty_body"
    assert preview.new_source == source
    result = apply_replace_body(repo, "m.ex", "M/f/1", ":new")
    assert result.applied is False
    assert (repo.root / "m.ex").read_bytes() == source


MULTI_BLOCK_THEN_DO_SOURCE = (
    b"defmodule M do\n  def f(1) do\n    :one\n  end\n  def f(x), do: x\nend\n"
)
BLOCK_UNRELATED_BLOCK_SOURCE = (
    b"defmodule M do\n  def f(1) do\n    :one\n  end\n"
    b"  def g, do: :g\n  def f(2) do\n    :two\n  end\nend\n"
)


@pytest.mark.parametrize("source", [MULTI_BLOCK_THEN_DO_SOURCE, BLOCK_UNRELATED_BLOCK_SOURCE])
def test_multi_clause_function_refuses_as_ambiguous(build_indexed_repo, source):
    repo = build_indexed_repo({"m.ex": source})
    preview = preview_replace_body(repo, "m.ex", "M/f/1", ":new")

    assert preview.ok is False
    assert preview.error_code == "ambiguous_target"
    assert (repo.root / "m.ex").read_bytes() == source


COMMENTED_SOURCE = (
    b"defmodule M do\n  def f do\n    # lead\n    :ok # trail\n    # tail\n  end\nend\n"
)
SEMICOLON_SOURCE = b"defmodule M do\n  def f do :ok; end\nend\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (COMMENTED_SOURCE, COMMENTED_SOURCE.replace(b":ok", b":new")),
        (SEMICOLON_SOURCE, SEMICOLON_SOURCE.replace(b":ok", b":new")),
    ],
)
def test_comments_and_separators_outside_statements_are_preserved(
    build_indexed_repo, source, expected
):
    repo = build_indexed_repo({"m.ex": source})
    preview = preview_replace_body(repo, "m.ex", "M/f/0", ":new")

    assert preview.ok is True, preview.validation.errors
    assert preview.new_source == expected


@pytest.mark.parametrize("source", [COMMENTED_SOURCE, SEMICOLON_SOURCE])
def test_same_body_round_trip_is_byte_identical(build_indexed_repo, source):
    repo = build_indexed_repo({"m.ex": source})
    preview = preview_replace_body(repo, "m.ex", "M/f/0", ":ok")

    assert preview.ok is True, preview.validation.errors
    assert preview.new_source == source
    assert preview.bytes_changed == 0


# --- Codex re-review of bffca3d (bug 914582b) --------------------------------
# Sentinels must never leak into offsets: body status is its own field, every
# offset is a real byte offset, and a LATER edit leaves the sig_hash of an
# empty or multi-clause def unchanged (negative offsets sliced from EOF did).

STATUS_SOURCE = (
    b"defmodule M do\n"
    b"  def empty(x) do\n"
    b"  end\n"
    b"  def multi(1) do\n"
    b"    :one\n"
    b"  end\n"
    b"  def multi(x), do: x\n"
    b"  def later do\n"
    b"    :later\n"
    b"  end\n"
    b"end\n"
)


def test_outline_and_inspect_report_body_status_with_real_offsets(build_indexed_repo):
    repo = build_indexed_repo({"m.ex": STATUS_SOURCE})
    statuses = {s["name_path"]: s["body_status"] for s in outline(repo, "m.ex")}

    assert statuses["M/empty/1"] == "empty"
    assert statuses["M/multi/1"] == "ambiguous"
    assert statuses["M/later/0"] == "ok"
    for sym in outline(repo, "m.ex"):
        assert 0 <= sym["start_byte"] <= sym["body_start"] <= sym["body_end"]
        assert sym["body_end"] <= len(STATUS_SOURCE)
    for name_path in ("M/empty/1", "M/multi/1", "M/later/0"):
        sym = inspect_symbol(repo, name_path, "m.ex")
        assert sym["body_status"] == statuses[name_path]
        assert 0 <= sym["body_start"] <= sym["body_end"] <= len(STATUS_SOURCE)


def test_sig_hash_of_empty_and_ambiguous_defs_ignores_later_edits(build_indexed_repo):
    repo = build_indexed_repo({"m.ex": STATUS_SOURCE})
    edited = build_indexed_repo(
        {"m.ex": STATUS_SOURCE.replace(b":later", b":changed_and_longer")},
        name="edited",
    )
    # sig_hash covers each def's head only, so a body edit to the later def
    # leaves every sig unchanged; the old sentinel slices made two of them move.
    for name_path in ("M/empty/1", "M/multi/1", "M/later/0"):
        before = inspect_symbol(repo, name_path, "m.ex")["sig_hash"]
        after = inspect_symbol(edited, name_path, "m.ex")["sig_hash"]
        assert before == after, name_path


def test_empty_and_ambiguous_still_refuse_after_status_split(build_indexed_repo):
    repo = build_indexed_repo({"m.ex": STATUS_SOURCE})
    empty = preview_replace_body(repo, "m.ex", "M/empty/1", ":new")
    multi = preview_replace_body(repo, "m.ex", "M/multi/1", ":new")

    assert (empty.ok, empty.error_code) == (False, "empty_body")
    assert (multi.ok, multi.error_code) == (False, "ambiguous_target")
    assert empty.new_source == STATUS_SOURCE
    assert multi.new_source == STATUS_SOURCE
