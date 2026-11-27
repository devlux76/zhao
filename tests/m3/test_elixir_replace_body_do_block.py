"""Bug 914582b: replace_body on an Elixir ``defp ... do ... end`` function whose
body is itself a ``case ... do ... end`` must accept the body as it stands
(a no-op) and accept a different valid body, with the def's line breaks and
indentation kept.

Shape mirrors mirai-agent-redux lib/mirai_redux/follow_through.ex
(MiraiRedux.FollowThrough/rows/3). Hermetic: tmp_path repo, no network.
"""

import pytest

from m2.conftest import build_indexed_repo  # noqa: F401 (imported fixture)
from zhao.write import preview_replace_body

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
