"""Elixir defdelegate indexing (bug:6de908c).

A ``defdelegate`` defines a function symbol in the delegating module, and
the delegate links to ``Target.(as|name)/arity``. Callers of the facade
resolve to the delegate symbol; the delegate's edge reaches the target.
Ground truth: the Elixir semantics in the card (xref on the redux copy),
pinned here as hand-written expectations, never the implementation.
"""

from m3.conftest import resolved_refs

FACADE_EX = (
    b"defmodule Facade do\n"
    b"  defdelegate recall_for(a, b \\\\ nil), to: Recall\n"
    b"  defdelegate live(x), to: Recall, as: :live_bookmarks\n"
    b"end\n"
)

RECALL_EX = (
    b"defmodule Recall do\n"
    b"  def recall_for(a, b), do: {a, b}\n"
    b"  def live_bookmarks(x), do: x\n"
    b"end\n"
)

USER_EX = (
    b"defmodule User do\n"
    b"  alias Facade\n"
    b"\n"
    b"  def go(x), do: Facade.live(x)\n"
    b"  def go2(a), do: Facade.recall_for(a, 1)\n"
    b"  def go3(a), do: Facade.recall_for(a)\n"
    b"end\n"
)

SOURCES = {"facade.ex": FACADE_EX, "recall.ex": RECALL_EX, "user.ex": USER_EX}


def test_delegate_is_a_function_symbol(build_indexed):
    ns = build_indexed(SOURCES, name="defdelegate-symbols")
    res = resolved_refs(ns.g)
    # callers of the facade resolve to the delegate symbol, through its arity
    assert ("user.ex", "Facade__live/1", "facade.ex", "Facade/live/1") in res
    assert ("user.ex", "Facade__recall_for/2", "facade.ex", "Facade/recall_for/2") in res


def test_delegate_default_arity_resolves(build_indexed):
    ns = build_indexed(SOURCES, name="defdelegate-defaults")
    res = resolved_refs(ns.g)
    # recall_for/2 carries a \\ default: the call with one argument is recall_for/1
    assert ("user.ex", "Facade__recall_for/1", "facade.ex", "Facade/recall_for/2") in res


def test_delegate_links_to_target_as_name(build_indexed):
    ns = build_indexed(SOURCES, name="defdelegate-target")
    res = resolved_refs(ns.g)
    # as: renames the target: the edge lands on live_bookmarks, not live
    assert ("facade.ex", "Recall__live_bookmarks/1", "recall.ex",
            "Recall/live_bookmarks/1") in res
    assert ("facade.ex", "Recall__recall_for/2", "recall.ex", "Recall/recall_for/2") in res


def test_delegate_line_not_reported_unresolved(build_indexed):
    ns = build_indexed(SOURCES, name="defdelegate-unresolved")
    from zhao.graph import _rows

    unresolved = {
        (r[0], r[1])
        for r in _rows(
            ns.g, "MATCH (r:Ref) WHERE r.resolved = false RETURN r.file, r.target_name"
        )
    }
    assert not any(f == "facade.ex" for f, _ in unresolved)
