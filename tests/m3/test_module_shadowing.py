"""M3.1 regression (bug c1dcd41): module-mapping shadowing + walk/read race.

A file ADD/REMOVE changes the graph File set that the exactly-one-candidate
module mapper consults. Existing importers must be re-resolved on that change
even when all of their refs are currently resolved — otherwise incremental
indexing diverges from a cold index of the same final repo (shape identity).

Also covers the walk->read race: a file listed by the walk but gone by the
time the engine opens it must be skipped, not crash the index run.
"""

import builtins

import pytest

from glyphon.graph import _rows, init_schema, open_graph
from glyphon.indexer import _walk_stats, index_repo

from m1.conftest import _write_proj
from m3.conftest import HELPER, assert_resolution_invariants, resolved_refs, uses_of

IMPORTER = b"from core import helper\n\ndef caller(x):\n    return helper(x)\n"

# (importer, base importee, newly added shadow):
#  - root shadow shadows sub/core.py via the root candidate
#  - nested shadow shadows sub/core.py via an ancestor-root candidate of the
#    deeper importer
_SHADOW_CASES = [
    ("sub/importer.py", "sub/core.py", "core.py"),
    ("sub/deep/importer.py", "sub/core.py", "sub/deep/core.py"),
]


@pytest.mark.parametrize("importer_rel, importee_rel, shadow_rel", _SHADOW_CASES)
def test_shadow_add_remove_incremental_equals_cold(
    build_indexed, importer_rel, importee_rel, shadow_rel
):
    sources = {importee_rel: HELPER, importer_rel: IMPORTER}
    tag = importer_rel.replace("/", "-")
    inc = build_indexed(sources, name=f"shadow-inc-{tag}")

    expected = [(importer_rel, "caller")]
    assert uses_of(inc.g, "helper") == expected  # unique candidate pre-shadow

    # ADD: a second `core.py` makes the module mapping ambiguous (exactly-one
    # rule ⇒ unresolved). The warm graph must agree with a cold index.
    final = dict(sources)
    final[shadow_rel] = HELPER
    (inc.repo / shadow_rel).write_bytes(HELPER)
    cold_add = build_indexed(final, name=f"shadow-cold-add-{tag}")
    assert uses_of(cold_add.g, "helper") == []  # cold ground truth

    index_repo(inc.repo, inc.g)
    assert uses_of(inc.g, "helper") == uses_of(cold_add.g, "helper")
    assert resolved_refs(inc.g) == resolved_refs(cold_add.g)
    assert_resolution_invariants(inc.g)

    # REMOVE: the unique candidate returns; warm must again equal cold.
    (inc.repo / shadow_rel).unlink()
    cold_remove = build_indexed(sources, name=f"shadow-cold-remove-{tag}")
    assert uses_of(cold_remove.g, "helper") == expected  # cold ground truth

    report = index_repo(inc.repo, inc.g)
    assert report.removed == 1
    assert uses_of(inc.g, "helper") == uses_of(cold_remove.g, "helper")
    assert resolved_refs(inc.g) == resolved_refs(cold_remove.g)
    assert_resolution_invariants(inc.g)


def test_walk_read_race_incremental_skips_vanished_file(tmp_path, monkeypatch):
    repo = tmp_path / "race-incremental"
    _write_proj(
        repo,
        {
            "a.py": b"def a():\n    return 1\n",
            "b.py": b"def b():\n    return 2\n",
        },
    )
    g = open_graph(tmp_path / "race-incremental-store")
    init_schema(g)
    assert index_repo(repo, g).indexed == 2

    (repo / "c.py").write_bytes(b"def c():\n    return 3\n")
    real_walk = _walk_stats

    def racing_walk(root):
        stats = real_walk(root)
        assert ("c.py",) == tuple(rel for rel, _, _ in stats if rel == "c.py")
        (repo / "c.py").unlink()  # deleted between walk snapshot and read
        return stats

    monkeypatch.setattr("glyphon.indexer._walk_stats", racing_walk)
    report = index_repo(repo, g)

    assert report.indexed == 0
    assert report.removed == 0
    assert [rel for rel, _, _ in real_walk(repo)] == ["a.py", "b.py"]
    assert _rows(g, "MATCH (f:File) RETURN f.path ORDER BY f.path") == [
        ["a.py"], ["b.py"]
    ]
    assert_resolution_invariants(g)


def test_walk_read_race_cold_skips_vanished_file(tmp_path, monkeypatch):
    repo = tmp_path / "race-cold"
    _write_proj(
        repo,
        {
            "a.py": b"def a():\n    return 1\n",
            "vanished.py": b"def vanished():\n    return 2\n",
        },
    )
    real_open = builtins.open

    def racing_open(file, *args, **kwargs):
        if str(file).endswith("/vanished.py") and args and args[0] == "rb":
            raise FileNotFoundError(str(file))  # gone between walk and open
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", racing_open)
    g = open_graph(tmp_path / "race-cold-store")
    init_schema(g)
    report = index_repo(repo, g)

    assert report.indexed == 1
    assert _rows(g, "MATCH (f:File) RETURN f.path ORDER BY f.path") == [["a.py"]]
    assert_resolution_invariants(g)
