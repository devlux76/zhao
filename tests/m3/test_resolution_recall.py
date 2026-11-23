"""M3.1 resolution-recall contract tests — docs/specs/m3-tests.md §1.

Red-first: the source-root / single-dot / re-export / freshness cases fail on
the pre-M3.1 behavior (repo-root + own-dir candidates only, first-present-wins,
relative imports never map). Flat top-level, local-shadow and multi-dot cases
are guards that must stay GREEN. Hermetic: tmp repos + tmp stores, one Ladybug
handle per store.

Coverage (§1): src-layout (cold+warm), nested package, one-hop __init__
re-export (+ deeper unresolved), ambiguous multi-root (zero-FP), local shadow
wins (+ M1 def+import ambiguity), top-level unchanged, freshness late-add,
freshness remove, walk-snapshot consistency, extended-manifest gate + M1 re-run.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from glyphon.indexer import _walk_stats, index_repo

from m1.conftest import _write_proj, rows
from m3.conftest import (
    FN,
    G,
    LEAF,
    assert_resolution_invariants,
    resolved_refs,
    src_layout_sources,
    uses_of,
)

ROOT = Path(__file__).resolve().parents[2]
M3_RUNNER = ROOT / "eval/m3_resolution/run.py"
M1_RUNNER = ROOT / "eval/m1_resolution/run.py"


def _cold( built):
    """The initial index is the cold (bulk COPY) path; assert resolution now."""
    return resolved_refs(built.g)


def _warm(built):
    """A second, unchanged index_repo is the warm (per-file) path; assert the
    same resolution survives it (no torn state, no lost USES)."""
    report = index_repo(built.repo, built.g)
    assert report.indexed == 0
    return resolved_refs(built.g)


# --- §1.1 src-layout package import (cold + warm) ---------------------------


def test_src_layout_package_import_cold_and_warm(build_indexed):
    built = build_indexed(src_layout_sources())
    expected = {("src/deep/importer.py", "fn", "src/pkg/mod.py", "fn")}

    assert _cold(built) == expected  # cold path
    assert _warm(built) == expected  # warm path
    assert uses_of(built.g, "fn") == [("src/deep/importer.py", "caller")]
    assert_resolution_invariants(built.g)


# --- §1.2 nested package ----------------------------------------------------


def test_nested_package_resolves_both_paths(build_indexed):
    built = build_indexed(
        {
            "src/a/__init__.py": b"",
            "src/a/b/__init__.py": b"",
            "src/a/b/c.py": G,
            "src/deep/nested.py": (
                b"from a.b.c import g\n\ndef caller(x):\n    return g(x)\n"
            ),
        }
    )
    expected = {("src/deep/nested.py", "g", "src/a/b/c.py", "g")}

    assert _cold(built) == expected
    assert _warm(built) == expected


# --- §1.3 __init__ re-export one hop (deeper unresolved) -------------------


def test_init_reexport_one_hop_resolved_deeper_unresolved(build_indexed):
    built = build_indexed(
        {
            "src/pkg/__init__.py": b"from .mod import fn\n",
            "src/pkg/mod.py": FN,
            "src/user.py": b"from pkg import fn\n\ndef caller(x):\n    return fn(x)\n",
            # deeper chain __init__ -> mod -> base must NOT resolve
            "src/chain/__init__.py": b"from .mod import fn\n",
            "src/chain/mod.py": b"from .base import fn\n",
            "src/chain/base.py": b"def fn(x):\n    return x + 9\n",
            "src/chain_user.py": (
                b"from chain import fn\n\ndef caller(x):\n    return fn(x)\n"
            ),
        }
    )
    resolved = _cold(built)

    assert ("src/user.py", "fn", "src/pkg/mod.py", "fn") in resolved  # one hop
    assert ("src/chain_user.py", "fn", "src/chain/base.py", "fn") not in resolved
    assert ("src/chain_user.py", "fn", "src/chain/mod.py", "fn") not in resolved
    assert_resolution_invariants(built.g)


def test_single_dot_relative_import_resolves_in_own_package_dir(build_indexed):
    built = build_indexed(
        {
            "src/pkg/__init__.py": (
                b"from .mod import fn\n\ndef wrapper(x):\n    return fn(x)\n"
            ),
            "src/pkg/mod.py": FN,
        }
    )
    assert _cold(built) == {("src/pkg/__init__.py", "fn", "src/pkg/mod.py", "fn")}


def test_multi_dot_relative_never_maps(build_indexed):
    built = build_indexed(
        {
            "src/pkg/mod.py": FN,
            "src/pkg/sub/x.py": (
                b"from ..mod import fn\n\ndef caller(x):\n    return fn(x)\n"
            ),
        }
    )
    assert _cold(built) == set()


# --- §1.4 ambiguous multi-root => UNRESOLVED (zero-FP, I2) -----------------


def test_ambiguous_multi_root_unresolved(build_indexed):
    built = build_indexed(
        {
            "pkg/mod.py": FN,          # root candidate
            "src/pkg/mod.py": FN,      # ancestor-root candidate
            "src/amb_user.py": (
                b"from pkg.mod import fn\n\ndef caller(x):\n    return fn(x)\n"
            ),
        }
    )
    assert _cold(built) == set()  # neither target may be chosen
    assert uses_of(built.g, "fn") == []
    assert_resolution_invariants(built.g)


# --- §1.5 local shadow wins (M1 rules unchanged) ---------------------------


def test_local_shadow_wins(build_indexed):
    built = build_indexed(
        {
            "pkg/mod.py": FN,
            "app.py": (
                b"def decoy():\n"
                b"    from pkg.mod import fn\n"
                b"    return fn\n"
                b"\n"
                b"def fn(x):\n"
                b"    return x * 99\n"
                b"\n"
                b"def caller(x):\n"
                b"    return fn(x)\n"
            ),
        }
    )
    assert _cold(built) == {("app.py", "fn", "app.py", "fn")}


def test_module_level_import_plus_def_stays_ambiguous(build_indexed):
    built = build_indexed(
        {
            "pkg/mod.py": FN,
            "app.py": (
                b"from pkg.mod import fn\n"
                b"\n"
                b"def fn(x):\n"
                b"    return x * 99\n"
                b"\n"
                b"def caller(x):\n"
                b"    return fn(x)\n"
            ),
        }
    )
    assert _cold(built) == set()


# --- §1.6 top-level unchanged ----------------------------------------------


def test_top_level_unchanged(build_indexed):
    built = build_indexed(
        {
            "arith.py": b"def add(a, b):\n    return a + b\n",
            "caller.py": (
                b"from arith import add\n\ndef use(a, b):\n    return add(a, b)\n"
            ),
        }
    )
    assert _cold(built) == {("caller.py", "add", "arith.py", "add")}
    assert uses_of(built.g, "add") == [("caller.py", "use")]
    assert_resolution_invariants(built.g)


# --- §1.7 freshness: late-added package file -------------------------------


def test_freshness_late_added_package_file(build_indexed):
    built = build_indexed(
        {
            "src/pkg/__init__.py": b"",
            # waiting importee does not exist yet -> initially unresolved
            "src/deep/waiting.py": (
                b"from pkg.late import latefn\n\ndef caller(x):\n    return latefn(x)\n"
            ),
        }
    )
    assert _cold(built) == set()  # precondition: no target yet

    (built.repo / "src/pkg/late.py").write_bytes(b"def latefn(x):\n    return x + 7\n")
    (built.repo / "src/deep/newcaller.py").write_bytes(
        b"from pkg.late import latefn\n\ndef caller(x):\n    return latefn(x)\n"
    )
    # same graph handle — NO re-activation of the repo
    index_repo(built.repo, built.g)

    expected_uses = {
        ("src/deep/newcaller.py", "caller"),
        ("src/deep/waiting.py", "caller"),
    }
    assert set(uses_of(built.g, "latefn")) == expected_uses
    assert (
        "src/deep/newcaller.py", "latefn", "src/pkg/late.py", "latefn"
    ) in resolved_refs(built.g)
    assert_resolution_invariants(built.g)


# --- §1.8 freshness: removed file -------------------------------------------


def test_freshness_removed_file_resets_refs_no_dangling_uses(build_indexed):
    built = build_indexed(
        {
            "src/pkg/__init__.py": b"",
            "src/pkg/mod.py": FN,
            # deep importer: needs the source-root mapping to resolve at all
            "src/deep/importer.py": (
                b"from pkg.mod import fn\n\ndef caller(x):\n    return fn(x)\n"
            ),
        }
    )
    assert ("src/deep/importer.py", "fn", "src/pkg/mod.py", "fn") in resolved_refs(built.g)

    (built.repo / "src/pkg/mod.py").unlink()
    index_repo(built.repo, built.g)

    assert rows(built.g, "MATCH (f:File {path: 'src/pkg/mod.py'}) RETURN count(f)")[0][0] == 0
    assert rows(
        built.g,
        "MATCH (r:Ref {file: 'src/deep/importer.py'}) RETURN r.resolved",
    ) == [[False]]
    assert uses_of(built.g, "fn") == []
    assert_resolution_invariants(built.g)


# --- §1.9 walk-snapshot consistency ----------------------------------------


def test_walk_snapshot_no_torn_stats_or_crash(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _write_proj(
        repo,
        {
            "a.py": b"def a():\n    pass\n",
            "b.py": b"def b():\n    pass\n",
            "c.py": b"def c():\n    pass\n",
        },
    )
    real_scandir = os.scandir
    state = {"done": False}

    def mutating_scandir(path="."):
        it = real_scandir(path)
        if not state["done"]:
            state["done"] = True
            # simulate a concurrent deletion mid-walk (single consistent pass)
            try:
                (repo / "b.py").unlink()
            except FileNotFoundError:
                pass
        return it

    monkeypatch.setattr(os, "scandir", mutating_scandir)
    stats = _walk_stats(repo)  # must not crash

    rels = [r for r, _, _ in stats]
    assert rels == ["a.py", "c.py"]  # sorted, unique, no ghost of the deleted file
    for rel, mtime_ns, size in stats:
        st = (repo / rel).stat()
        assert (mtime_ns, size) == (st.st_mtime_ns, st.st_size)  # no torn stats


# --- §1.10 extended-manifest gate + M1 unchanged ---------------------------


def _run_runner(path: Path):
    return subprocess.run(
        [sys.executable, str(path), "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_extended_manifest_gate_is_100_percent():
    proc = _run_runner(M3_RUNNER)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    summary = json.loads(proc.stdout)

    assert summary["gate_pass"] is True
    assert summary["results"], "manifest has no sections"
    for res in summary["results"]:
        assert res["precision"] == 1.0
        assert res["recall"] == 1.0
        assert res["false_positives"] == []
        assert res["misses"] == []
        assert res["manifest_missing_from_corpus"] == []
        assert res["corpus_refs_missing_from_manifest"] == []
        assert res["gate_pass"] is True


def test_m1_manifest_unchanged_rerun():
    proc = _run_runner(M1_RUNNER)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["gate_pass"] is True
    for res in summary["results"]:
        assert res["precision"] == 1.0
        assert res["gate_pass"] is True
