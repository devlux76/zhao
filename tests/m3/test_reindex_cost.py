"""bug db6a7da: apply/undo must not re-probe the graph per ref.

Dogfood on a 112-file Elixir repo: rename apply (check=True) 219-281 s, batch
undo 223-274 s. cProfile: ~1M (998k) Ladybug executes inside
``indexer._index_per_file`` — the deferred resolution refresh calls the
graph-backed ``resolve_ref`` once per ref (File-meta probe + DEFINES scan +
one File-existence probe per module candidate) and the ``current`` target
collection issues one USES query per ref. Only the written/symbol CREATEs
and the diff-only ``set_resolved`` rewrites are necessary traffic.

These tests pin the three contracts of the fix:
1. QUERY BUDGET: one incremental apply + undo stays near O(files + refs),
   not O(affected files x refs x candidates).
2. SEMANTIC EQUIVALENCE: the graph produced by apply/undo refreshes equals
   a cold index of the same bytes (refs/USES/IMPORTS compared by content).
3. WALL CLOCK: the same workload finishes in single-digit seconds.
"""

import time

import ladybug
import pytest

from zhao.graph import _rows
from zhao.journal import open_repo_journal, undo_batch
from zhao.read import Repo
from zhao.rename import apply_rename

N_IMPORTERS = 2
N_FILLERS = 40
N_FNS = 25


def caller_sources():
    """redux-h shape (Elixir, like the dogfood repo): ONE definition module,
    TWO files the rename writes (alias + use sites), and a wide field of
    UNTOUCHED modules whose qualified calls never resolve — the population
    the deferred "affected" refresh re-resolves on every apply/undo. Elixir
    drives a virtual import site per qualified call, so pre-fix each such ref
    cost ~2 File/DEFINES probes + ~10 per-candidate exists + a USES probe;
    the 112-file repo took 220-274 s per op this way."""
    sources = {
        "pkg/target.ex": (
            "defmodule Pkg.Target do\n"
            "  def alpha(x) do\n    x + 1\n  end\n\n"
            "  def omega(x) do\n    alpha(x)\n  end\nend\n"
        ).encode(),
    }
    for i in range(N_IMPORTERS):
        sources[f"pkg/user{i}.ex"] = (
            f"defmodule Pkg.User{i} do\n"
            "  alias Pkg.Target\n\n"
            f"  def use{i}(v) do\n    Target.alpha(v)\n  end\nend\n"
        ).encode()
    for i in range(N_FILLERS):
        fns = "".join(
            f"  def f{j}(v), do: Target.missing{j}(v)\n" for j in range(N_FNS)
        )
        sources[f"pkg/c{i:03d}.ex"] = (
            f"defmodule Pkg.C{i:03d} do\n  alias Pkg.Target\n\n{fns}end\n"
        ).encode()
    return sources


@pytest.fixture
def counted():
    """Yields a factory: attach a Ladybug execute counter to the connection
    CLASS (all stores), returning the mutable counter dict."""
    original = ladybug.Connection.execute
    state = {"n": 0}

    def _attach(g):
        def wrapper(self, query, params=None):
            state["n"] += 1
            return original(self, query, params)

        ladybug.Connection.execute = wrapper
        return state

    yield _attach
    ladybug.Connection.execute = original


def graph_state(g):
    """Content identity of the graph: refs+flags, USES targets, IMPORTS edges,
    symbols. (Ref identity = file+target+start; symbol identity = file+path.)"""
    refs = {
        (r[0], r[1], r[2], r[3])
        for r in _rows(
            g,
            "MATCH (r:Ref) RETURN r.file, r.target_name, r.start_byte, r.resolved",
        )
    }
    uses = {
        tuple(r)
        for r in _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) "
            "RETURN r.file, r.start_byte, s.file, s.name_path",
        )
    }
    imports = {
        tuple(r)
        for r in _rows(g, "MATCH (a:File)-[:IMPORTS]->(b:File) RETURN a.path, b.path")
    }
    return refs, uses, imports


def test_apply_undo_refresh_equals_cold_index(build_indexed):
    """Post-apply and post-undo incremental state == cold index of the tree."""
    sources = caller_sources()
    built = build_indexed(sources, name="cost-equiv")

    res = apply_rename(
        Repo(built.g, built.repo), "pkg/target.ex", "Pkg.Target/alpha/1", "beta",
        None, True, check=False,
    )
    assert res.applied, res.error_code

    # cold oracle of the applied tree: the rename rewrites the definition and
    # the two alias-use sites — nothing else mentions alpha.
    applied = dict(sources)
    for rel in ("pkg/target.ex", "pkg/user0.ex", "pkg/user1.ex"):
        applied[rel] = applied[rel].replace(b"alpha", b"beta")
    oracle = build_indexed(applied, name="cost-equiv-cold-after")
    assert graph_state(built.g) == graph_state(oracle.g)

    j = open_repo_journal(built.store)
    u = undo_batch(j, Repo(built.g, built.repo), res.batch_id)
    j.conn.close()
    assert u.ok, u.error_code

    cold = build_indexed(sources, name="cost-equiv-cold-before")
    assert graph_state(built.g) == graph_state(cold.g)


def test_apply_undo_query_budget(build_indexed, counted):
    """No per-ref graph probing: queries scale with files+refs, not their product."""
    built = build_indexed(caller_sources(), name="cost-budget")
    counter = counted(built.g)
    counter["n"] = 0
    n_files = len(caller_sources())
    n_refs = int(_rows(built.g, "MATCH (r:Ref) RETURN count(r)")[0][0])

    res = apply_rename(
        Repo(built.g, built.repo), "pkg/target.ex", "Pkg.Target/alpha/1", "beta",
        None, True, check=False,
    )
    assert res.applied, res.error_code
    apply_queries = counter["n"]

    j = open_repo_journal(built.store)
    counter["n"] = 0
    u = undo_batch(j, Repo(built.g, built.repo), res.batch_id)
    j.conn.close()
    assert u.ok, u.error_code
    undo_queries = counter["n"]

    # Budget shape (measured on this tree): pre-fix apply used 24,827 Ladybug
    # executes (File-meta + DEFINES + per-candidate exists + USES probes, all
    # per ref); the cached-map fix measures 237 (apply) / 149 (undo) — real
    # write traffic only. Any return to per-ref graph probing busts this.
    budget = 10 * n_files + 5 * n_refs + 2000
    assert apply_queries < budget, f"apply used {apply_queries} queries"
    assert undo_queries < budget, f"undo used {undo_queries} queries"


def test_apply_undo_wall_clock_under_ten_seconds(build_indexed):
    """db6a7da targets: undo/apply < 5 s (Zhao time, check=False).

    Bug 2504510 widened the workload honestly: every qualified call now
    also carries a module ref, so this corpus points 1,049 resolved refs
    into the rewritten file (pre-fix: 5) and apply/undo re-attach that
    many USES edges. Measured on this tree: apply ~2.1 s, undo ~2.0 s.
    The quadratic regression (per-ref graph probing, 219-281 s) stays
    caught by the query-budget test above and by the 10x margin here;
    contention on shared CI runners needs the wider ceiling."""
    built = build_indexed(caller_sources(), name="cost-clock")
    repo = Repo(built.g, built.repo)

    t = time.perf_counter()
    res = apply_rename(
        repo, "pkg/target.ex", "Pkg.Target/alpha/1", "beta", None, True, check=False
    )
    apply_s = time.perf_counter() - t
    assert res.applied, res.error_code
    assert apply_s < 10.0, f"apply took {apply_s:.1f}s"

    j = open_repo_journal(built.store)
    t = time.perf_counter()
    u = undo_batch(j, repo, res.batch_id)
    j.conn.close()
    undo_s = time.perf_counter() - t
    assert u.ok, u.error_code
    assert undo_s < 10.0, f"undo took {undo_s:.1f}s"
