"""Shared fixtures + builders for the M3.1 resolution-recall suite.

Hermetic: every repo and Ladybug store lives under pytest's tmp_path; no
network, no services. Reuses the M1 builders (``m1.conftest._write_proj``,
``rows``, ``state_dir``) exactly as the M2 suite does. One Ladybug handle per
store: the ``build_indexed`` factory opens a fresh graph at a distinct store
path per call and never reopens it (two handles corrupt a store).

The package-layout fixtures place the package root at an ANCESTOR directory of
the importer (``src/``) rather than the importer's own dir — this is the case
the old repo-root + own-dir candidate list cannot see, so it is the behavioral
RED while the flat top-level controls stay GREEN.
"""

import subprocess
from types import SimpleNamespace

import pytest

from zhao.graph import _rows, init_schema, open_graph
from zhao.indexer import index_repo

from m1.conftest import _write_proj, rows, state_dir  # noqa: F401  (reused fixtures)


# --- canonical package-layout source bytes ---------------------------------

FN = b"def fn(x):\n    return x + 1\n"
HELPER = b"def helper(x):\n    return x + 2\n"
LEAF = b"def leaf(x):\n    return x + 3\n"
G = b"def g(x):\n    return x + 4\n"


def src_layout_sources() -> dict:
    """Minimal src-layout corpus: pkg/mod.py under src/, deep importer.

    The importer lives at ``src/deep/importer.py`` so ``src/`` is an ancestor
    root (not its own dir and not the repo root) — the source-root candidate
    rule is load-bearing here.
    """
    return {
        "src/pkg/__init__.py": b"",
        "src/pkg/mod.py": FN,
        "src/deep/importer.py": (
            b"from pkg.mod import fn\n"
            b"\n"
            b"def caller(x):\n"
            b"    return fn(x)\n"
        ),
    }


# --- graph-construction factory --------------------------------------------


@pytest.fixture
def build_indexed(tmp_path):
    """Factory: write a hermetic repo, open ONE graph, run the cold index.

    Returns SimpleNamespace(repo, g, store, report). Each call gets a distinct
    repo + store (never reopen a ladybug store — two handles corrupt it).
    """
    counter = 0

    def _build(sources, *, name=None, git=False):
        nonlocal counter
        counter += 1
        name = name or f"repo{counter}"
        root = tmp_path / name
        _write_proj(root, sources)
        if git:
            subprocess.run(["git", "init", "-q", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
        store = tmp_path / f"{name}-store"
        g = open_graph(store)
        init_schema(g)
        report = index_repo(root, g)
        return SimpleNamespace(repo=root, g=g, store=store, report=report)

    return _build


# --- observation helpers (contract-level: stored refs / USES) ---------------


def uses_of(g, name_path: str) -> list[tuple]:
    """Mirror of read.uses over a raw graph: (file, in_symbol) per resolved use."""
    ids = [
        r[0]
        for r in _rows(
            g,
            "MATCH (s:Symbol) WHERE s.name_path = $n OR s.name_path ENDS WITH $suf RETURN s.id",
            {"n": name_path, "suf": "/" + name_path},
        )
    ]
    if not ids:
        return []
    return [
        (r[0], r[1])
        for r in _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) WHERE s.id IN $ids "
            "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(e:Symbol) "
            "RETURN r.file, e.name_path ORDER BY r.file, r.start_byte",
            {"ids": ids},
        )
    ]


def resolved_refs(g) -> set[tuple]:
    """(file, target_name, s.file, s.name_path) for every resolved ref."""
    return {
        tuple(r)
        for r in _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.file, r.target_name, s.file, s.name_path",
        )
    }


def assert_resolution_invariants(g) -> None:
    """Every resolved ref has a USES edge; every USES edge lands on a Symbol;
    and no ref holds more than one USES edge (bca96ab: re-resolution REPLACES
    the edge, it never stacks a second one)."""
    resolved = {r[0] for r in _rows(g, "MATCH (r:Ref) WHERE r.resolved = true RETURN r.id")}
    with_uses = {r[0] for r in _rows(g, "MATCH (r:Ref)-[:USES]->() RETURN DISTINCT r.id")}
    assert resolved == with_uses
    assert _rows(g, "MATCH ()-[e:USES]->() RETURN count(e)")[0][0] == _rows(
        g, "MATCH (:Ref)-[e:USES]->(:Symbol) RETURN count(e)"
    )[0][0]
    counts: dict[int, int] = {}
    for (rid,) in _rows(g, "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.id"):
        counts[rid] = counts.get(rid, 0) + 1
    multi = [rid for rid, n in counts.items() if n > 1]
    assert not multi, f"refs with multiple USES edges (bca96ab): {multi}"
