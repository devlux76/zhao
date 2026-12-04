"""Repo modules shadowing a stdlib name are calls, not external imports."""

from m2.conftest import build_indexed_repo  # noqa: F401 (fixture)

from zhao.graph import _rows
from zhao.indexer import index_repo
from zhao.read import status

SHADOW = b"def make():\n    return 1\n"
IMPORTER = b"from types import make\n\nmake()\n"


def _ref(repo, name):
    return _rows(
        repo.graph,
        "MATCH (r:Ref) WHERE r.target_name = $n RETURN r.kind, r.resolved",
        {"n": name},
    )


def test_repo_module_shadowing_stdlib_becomes_a_broken_call(build_indexed_repo):
    repo = build_indexed_repo({"types.py": SHADOW, "a.py": IMPORTER})
    assert status(repo)["unresolved"] == 0
    assert _ref(repo, "make") == [["external_call", True]]

    (repo.root / "types.py").write_bytes(b"value = 1\n")
    index_repo(repo.root, repo.graph)

    assert status(repo)["unresolved"] == 1
    assert _ref(repo, "make") == [["call", False]]


def test_unshadowed_stdlib_imports_stay_external(build_indexed_repo):
    repo = build_indexed_repo({
        "app.py": (
            b"import os\n"
            b"\n"
            b"os.getcwd()\n"
            b"\n"
            b"from json import dumps\n"
            b"\n"
            b"dumps(1)\n"
        ),
    })
    report = status(repo)
    assert report["unresolved"] == 0
    assert report["external"] == 1
    assert _ref(repo, "dumps") == [["external_call", False]]
    assert _ref(repo, "os.getcwd") == [["attribute_call", False]]
