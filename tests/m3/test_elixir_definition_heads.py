"""Issue #43 (definition-head half): a def clause head is not a call of its
own function.

The Elixir pack deliberately indexes a synthetic USES ref on every def clause
head name so rename rewrites secondary clauses (renamer half, unchanged).
Those refs made ``read.uses`` report a definition as its own caller, so
``preview_delete`` refused with ``has_callers`` for a function nobody calls.
``uses`` now drops exactly those declaration-name spans: real recursion,
guards, captures and qualified callers stay.

Deleting a MULTI-clause function is still refused: its merged symbol range
can cover definitions between the clauses, so ``delete`` reports
``ambiguous_target`` without writing. The ExUnit attribution half of #43
(test do-blocks as symbols) is not here.
"""

from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)
from zhao.read import uses
from zhao.rename import preview_rename
from zhao.write import apply_delete, preview_delete

# Three clauses with the same arity: a bare default-arg head, a literal
# clause, and a guarded clause. Every head is a synthetic USES ref today.
MULTI_EX = (
    b"defmodule Heads.Multi do\n"
    b"  def label(x \\\\ 0)\n"
    b"  def label(0), do: :zero\n"
    b"  def label(n) when is_integer(n), do: {:ok, n}\n"
    b"end\n"
)

# Same symbol split around an unrelated neighbour: the merged label range
# would swallow keep/1 if delete trusted it.
INTERLEAVED_EX = (
    b"defmodule Heads.Interleaved do\n"
    b"  def label(0), do: :zero\n"
    b"  def keep(x), do: x\n"
    b"  def label(n) when is_integer(n), do: n\n"
    b"end\n"
)

SINGLE_EX = b"defmodule Heads.Single do\n  def gone(x), do: x\nend\n"
EMPTY_EX = b"defmodule Heads.Empty do\n  def gone\nend\n"

# Two definitions on ONE line: the whole-line splice must not take the peer.
PEER_EX = (
    b"defmodule Heads.Peer do\n"
    b"  def first(), do: :zero; def unrelated(), do: :needed\n"
    b"end\n"
)
# A trailing comment belongs to the deleted definition: still deletable.
COMMENT_EX = b"defmodule Heads.Comment do\n  def gone(x), do: x  # note\nend\n"

# A dotted module (the real-corpus shape) so the bare recursive call resolves.
RECUR_EX = (
    b"defmodule Heads.Counter do\n"
    b"  def count(0), do: :done\n"
    b"  def count(n), do: count(n - 1)\n"
    b"end\n"
)
USER_EX = (
    b"defmodule Heads.User do\n"
    b"  alias Heads.Counter\n"
    b"  def go, do: Counter.count(3)\n"
    b"  def cap, do: &Counter.count/1\n"
    b"end\n"
)


def test_uses_filters_every_clause_head_including_guard_and_defaults(
    build_indexed_repo,
):
    repo = build_indexed_repo({"multi.ex": MULTI_EX})

    assert uses(repo, "Heads.Multi/label/1") == []


def test_uses_keeps_body_recursion_captures_and_qualified_callers(
    build_indexed_repo,
):
    repo = build_indexed_repo({"counter.ex": RECUR_EX, "user.ex": USER_EX})
    sources = {"counter.ex": RECUR_EX, "user.ex": USER_EX}

    hits = uses(repo, "Heads.Counter/count/1")

    assert [
        (h["file"], sources[h["file"]][h["start_byte"] : h["end_byte"]])
        for h in hits
    ] == [
        ("counter.ex", b"count(n - 1)"),   # recursion inside the body
        ("user.ex", b"Counter.count(3)"),  # qualified caller
        ("user.ex", b"&Counter.count/1"),  # capture
    ]


def test_delete_multi_clause_refuses_the_merged_range(build_indexed_repo):
    repo = build_indexed_repo({"interleaved.ex": INTERLEAVED_EX})

    res = preview_delete(repo, "interleaved.ex", "Heads.Interleaved/label/1")
    assert res.ok is False
    assert res.error_code == "ambiguous_target"

    applied = apply_delete(repo, "interleaved.ex", "Heads.Interleaved/label/1")
    assert applied.applied is False
    assert applied.error_code == "ambiguous_target"
    # nothing may be written: keep/1 sits inside the merged span
    assert (repo.root / "interleaved.ex").read_bytes() == INTERLEAVED_EX


def test_delete_single_clause_definition_still_works(build_indexed_repo):
    repo = build_indexed_repo({"single.ex": SINGLE_EX})

    res = preview_delete(repo, "single.ex", "Heads.Single/gone/1")
    assert res.ok is True, res.error_code
    assert res.new_source == b"defmodule Heads.Single do\nend\n"

    applied = apply_delete(repo, "single.ex", "Heads.Single/gone/1")
    assert applied.applied is True
    assert (repo.root / "single.ex").read_bytes() == res.new_source


def test_delete_empty_body_declaration_stays_deletable(build_indexed_repo):
    repo = build_indexed_repo({"empty.ex": EMPTY_EX})

    res = preview_delete(repo, "empty.ex", "Heads.Empty/gone/0")

    assert res.ok is True, res.error_code
    assert res.new_source == b"defmodule Heads.Empty do\nend\n"


def test_delete_refuses_a_peer_definition_on_the_same_line(
    build_indexed_repo,
):
    repo = build_indexed_repo({"peer.ex": PEER_EX})

    res = preview_delete(repo, "peer.ex", "Heads.Peer/first/0")
    assert res.ok is False
    assert res.error_code == "ambiguous_target"

    applied = apply_delete(repo, "peer.ex", "Heads.Peer/first/0")
    assert applied.applied is False
    assert applied.error_code == "ambiguous_target"
    # the peer def survives byte-for-byte
    assert (repo.root / "peer.ex").read_bytes() == PEER_EX


def test_delete_keeps_working_with_a_trailing_comment(build_indexed_repo):
    repo = build_indexed_repo({"comment.ex": COMMENT_EX})

    res = preview_delete(repo, "comment.ex", "Heads.Comment/gone/1")

    assert res.ok is True, res.error_code
    assert res.new_source == b"defmodule Heads.Comment do\nend\n"


def test_rename_still_rewrites_secondary_clause_heads(build_indexed_repo):
    """The indexed clause-head refs survive the uses filter: rename still
    covers every clause (unchanged renamer half)."""
    repo = build_indexed_repo({"counter.ex": RECUR_EX})

    p = preview_rename(
        repo, path="counter.ex", name_path="Heads.Counter/count/1",
        new_name="tally",
    )

    assert p.ok is True, p.error_code
    assert p.new_sources["counter.ex"] == (
        b"defmodule Heads.Counter do\n"
        b"  def tally(0), do: :done\n"
        b"  def tally(n), do: tally(n - 1)\n"
        b"end\n"
    )