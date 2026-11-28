"""Elixir graph-resolution tests — docs/specs/elixir-pack.md §5/§9 (bug f6fc93e).

Red-first: zhao.packs.elixir does not exist yet. Ground truth is the
hand-verified resolution table below (spec §9), never the implementation.
Uses the M3 hermetic builder (one Ladybug handle per store) and the
contract-level observation helpers.
"""

from zhao.graph import _rows
from zhao.indexer import index_repo
from zhao.packs import get_pack
from m1.elixir_util import ELIXIR_SOURCES
from m3.conftest import assert_resolution_invariants, resolved_refs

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
