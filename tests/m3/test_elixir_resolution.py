"""Elixir graph-resolution tests — docs/specs/elixir-pack.md §5/§9 (bug f6fc93e).

Red-first: zhao.packs.elixir does not exist yet. Ground truth is the
hand-verified resolution table below (spec §9), never the implementation.
Uses the M3 hermetic builder (one Ladybug handle per store) and the
contract-level observation helpers.
"""

import pytest

from zhao.graph import _rows
from zhao.indexer import index_repo
from zhao.packs import get_pack
from m1.elixir_util import ELIXIR_SOURCES
from m3.conftest import assert_resolution_invariants, resolved_refs, uses_of

# Hand-verified ground truth: every resolution in the corpus, plus the
# refusals that prove zero-FP (externals, bare unknown, dynamic dispatch).
RESOLVED = {
    ("helper.ex", "Helper/double/1", "helper.ex", "Helper/double/1"),
    ("helper.ex", "Helper/apply_twice/2", "helper.ex", "Helper/apply_twice/2"),
    ("helper.ex", "Helper/normalize/1", "helper.ex", "Helper/normalize/1"),
    ("helper.ex", "Helper/capture_check/0", "helper.ex", "Helper/capture_check/0"),
    ("helper.ex", "Helper/@multiplier", "helper.ex", "Helper/@multiplier"),
    ("app.ex", "Helper__double/1", "helper.ex", "Helper/double/1"),
    ("app.ex", "Helper__apply_twice/1", "helper.ex", "Helper/apply_twice/2"),
    ("app.ex", "App__run/1", "app.ex", "App/run/1"),
    ("app.ex", "App/run/1", "app.ex", "App/run/1"),
    ("app.ex", "App/dyn/1", "app.ex", "App/dyn/1"),
    ("app.ex", "App/ident/1", "app.ex", "App/ident/1"),
    ("app.ex", "__MODULE__", "app.ex", "App"),
    # module refs (bug 2504510): alias targets and written qualifiers
    ("app.ex", "mod:Helper", "helper.ex", "Helper"),
    ("app.ex", "mod:App", "app.ex", "App"),
}
UNRESOLVED = {
    ("app.ex", "App/double/1"),                # bare call to an unimported function
    ("app.ex", "stat"),                    # dynamic dispatch: attribute_call
}
# bug 5f38e6d: stdlib/dep remote calls and their qualifier module refs are
# marked external_call, and the Kernel guard call ``is_integer(v)`` in
# helper.ex is no longer emitted at all (auto-imported name the module does
# not define) — it used to sit in UNRESOLVED as permanent noise.
EXTERNAL = {
    ("app.ex", ":gen_statem__call/1"),      # erlang atom module
    ("app.ex", "GenServer__start_link/1"),  # stdlib, no present candidate
    ("app.ex", "mod:GenServer"),            # qualifier refs (bug 2504510)
    ("app.ex", "mod:Logger"),
}


def test_pack_registered():
    assert get_pack("elixir").language_id == "elixir"
    assert get_pack("elixir").extensions == (".ex", ".exs")


def test_corpus_resolution_is_exact(build_indexed):
    ns = build_indexed(ELIXIR_SOURCES, name="elixir-res")
    assert resolved_refs(ns.g) == RESOLVED
    assert_resolution_invariants(ns.g)  # resolved <=> USES; USES land on Symbols


def test_corpus_refusals_are_exact(build_indexed):
    ns = build_indexed(ELIXIR_SOURCES, name="elixir-refusals")
    unresolved = {
        (r[0], r[1])
        for r in _rows(
            ns.g,
            "MATCH (r:Ref) WHERE r.resolved = false AND r.kind <> 'external_call' "
            "RETURN r.file, r.target_name",
        )
    }
    assert unresolved == UNRESOLVED  # zero-FP: refusals are exactly these
    external = {
        (r[0], r[1])
        for r in _rows(
            ns.g,
            "MATCH (r:Ref) WHERE r.kind = 'external_call' "
            "RETURN r.file, r.target_name",
        )
    }
    assert external == EXTERNAL  # bug 5f38e6d: marked external, not unresolved


def test_imports_edges(build_indexed):
    ns = build_indexed(ELIXIR_SOURCES, name="elixir-edges")
    edges = {
        (a, b)
        for a, b in _rows(
            ns.g, "MATCH (a:File)-[:IMPORTS]->(b:File) RETURN a.path, b.path"
        )
    }
    # alias target mapped; externals (GenServer, Logger, Helper.Sub...) no edge
    assert edges == {("app.ex", "helper.ex")}


def test_incremental_reindex_is_stable(build_indexed):
    ns = build_indexed(ELIXIR_SOURCES, name="elixir-stable")
    report = index_repo(ns.repo, ns.g)
    assert report.skipped == 2  # unchanged bytes: hash skip
    assert resolved_refs(ns.g) == RESOLVED
    assert_resolution_invariants(ns.g)


# --- bug 9fae8d0: module -> file comes from the INDEXED defmodules ----------


@pytest.mark.parametrize("incremental", [False, True], ids=["cold", "incremental"])
def test_indexed_module_paths(build_indexed, incremental):
    """Issue #26: a module maps to the file whose index records the defmodule,
    not to the snake_case guess. Shapes: Demo.OpenCode lives in opencode.ex
    while the conventional path open_code.ex holds a DIFFERENT module (a pure
    naming guess misroutes); Demo.Gateway.Socket/Admin are second/nested
    defmodules sharing gateway.ex; the .exs test module owns defp helpers.
    Convention stays as the fallback (no indexed Demo.Gateway entry maps:
    gateway.ex IS indexed — refusal below uses a wholly absent module)."""
    sources = {
        "lib/opencode.ex": b"""defmodule Demo.OpenCode do
  def sessions(x), do: page(x)
  defp page(x), do: x
end
""",
        # The conventional path exists but defines a different module.
        "lib/open_code.ex": b"defmodule Other do\nend\n",
        "lib/gateway.ex": b"""defmodule Demo.Gateway do
  defmodule Socket do
    @history_entries 10
    def size(), do: @history_entries
  end
end
defmodule Demo.Gateway.Admin do
  def size(), do: limit()
  defp limit(), do: 1
end
""",
        "test/executive_test.exs": b"""defmodule Demo.ExecutiveTest do
  alias Demo.OpenCode
  def run(x), do: forward_loop(OpenCode.sessions(x))
  defp forward_loop(x), do: x
end
""",
    }
    if incremental:
        built = build_indexed({"seed.ex": b"defmodule Seed do\nend\n"})
        for path, source in sources.items():
            dest = built.repo / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source)
        index_repo(built.repo, built.g)
    else:
        built = build_indexed(sources)

    cases = {
        # cross-file call through an alias whose module is indexed to an
        # irregular file (was: mapped to open_code.ex => nothing).
        "Demo.OpenCode/sessions/1": ("test/executive_test.exs", "Demo.ExecutiveTest/run/1"),
        # same-file local hop, def heads included (was: refused).
        "Demo.OpenCode/page/1": ("lib/opencode.ex", "Demo.OpenCode/sessions/1"),
        # attribute + defp inside a SECOND/NESTED defmodule in a shared file.
        "Demo.Gateway.Socket/@history_entries": ("lib/gateway.ex", "Demo.Gateway.Socket/size/0"),
        "Demo.Gateway.Admin/limit/0": ("lib/gateway.ex", "Demo.Gateway.Admin/size/0"),
        # defp local to an .exs TEST module (was: only .ex was probed).
        "Demo.ExecutiveTest/forward_loop/1": ("test/executive_test.exs", "Demo.ExecutiveTest/run/1"),
    }
    for target, call_site in cases.items():
        assert call_site in uses_of(built.g, target), target

    assert _rows(built.g, """
        MATCH (a:File {path: 'test/executive_test.exs'})-[:IMPORTS]->(b:File)
        RETURN b.path
    """) == [["lib/opencode.ex"]]
    assert_resolution_invariants(built.g)


def test_editing_module_membership_refreshes_unchanged_callers(build_indexed):
    """A module moving between files re-targets callers that were NOT written
    (the indexed mapping is only correct after the membership-change refresh);
    two files defining one module => ambiguous => refuse, never guess."""
    caller = "lib/caller.ex"
    target = "Demo.OpenCode/sessions/1"
    replacement = "lib/replacement.ex"
    definition = b"defmodule Demo.OpenCode do\n  def sessions(x), do: x\nend\n"
    unrelated = b"defmodule Other do\nend\n"
    built = build_indexed({
        caller: b"defmodule Caller do\n  def run(x), do: Demo.OpenCode.sessions(x)\nend\n",
        "lib/opencode.ex": definition,
        replacement: unrelated,
    })
    site = (caller, "Caller/run/1")
    assert site in uses_of(built.g, target)

    (built.repo / replacement).write_bytes(definition)
    assert index_repo(built.repo, built.g).indexed == 1
    assert site not in uses_of(built.g, target)

    (built.repo / replacement).write_bytes(unrelated)
    assert index_repo(built.repo, built.g).indexed == 1
    assert site in uses_of(built.g, target)
    assert_resolution_invariants(built.g)
