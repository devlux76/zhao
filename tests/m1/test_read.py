"""read.py contract tests — docs/specs/m1-tests.md §7 (m1.md §3.6).

All read functions are pure reads over an activated Repo; indexing is done
explicitly in fixtures (activate_repo must NOT auto-index).
"""

import hashlib

import pytest

from glyphon.indexer import index_repo
from glyphon.read import (
    activate_repo,
    diagnostics,
    impact,
    inspect_symbol,
    outline,
    search,
    status,
    uses,
    where,
)
from glyphon.state import repo_store_dir

CHAIN_BYTES = (
    b"def c():\n"
    b"    return 1\n"
    b"\n"
    b"def b():\n"
    b"    return c()\n"
    b"\n"
    b"def a():\n"
    b"    return b()\n"
)


@pytest.fixture
def repo(proj, state_dir):
    r = activate_repo(proj, state_dir=state_dir)
    index_repo(proj, r.graph)
    return r


@pytest.fixture
def chain_repo(tmp_path):
    root = tmp_path / "chain"
    root.mkdir()
    (root / "chain.py").write_bytes(CHAIN_BYTES)
    r = activate_repo(root, state_dir=tmp_path / "chain-state")
    index_repo(root, r.graph)
    return r


def test_activate_does_not_index(proj, state_dir):
    r = activate_repo(proj, state_dir=state_dir)

    st = status(r)  # schema present: status queries succeed
    assert st["files"] == 0
    assert st["symbols"] == 0
    assert st["refs"] == 0
    assert st["stale"] == []
    # store lives under the caller-provided state dir
    assert repo_store_dir(proj, state_dir).exists()


def test_status(repo, ground_truth):
    st = status(repo)

    assert st["files"] == ground_truth["totals"]["files"]
    assert st["symbols"] == ground_truth["totals"]["symbols"]
    assert st["refs"] == ground_truth["totals"]["refs"]
    assert st["unresolved"] == ground_truth["totals"]["unresolved"]
    assert st["stale"] == []


def test_outline(repo):
    symbols = outline(repo, "pkg/core.py")

    assert [s["name_path"] for s in symbols] == ["helper", "Calc", "Calc/double"]
    assert [s["kind"] for s in symbols] == ["function", "class", "method"]
    starts = [s["start_byte"] for s in symbols]
    assert starts == sorted(starts)
    for s in symbols:
        assert {"end_byte", "body_start", "body_end"} <= set(s)


def test_inspect(repo, fixture_sources):
    rec = inspect_symbol(repo, "Calc/double")

    assert rec is not None
    assert rec["file"] == "pkg/core.py"
    assert rec["name_path"] == "Calc/double"
    assert rec["kind"] == "method"
    source = fixture_sources["pkg/core.py"]
    # sig_hash = sha256 of signature bytes (definition start -> body start)
    sig = source[rec["start_byte"] : rec["body_start"]]
    assert rec["sig_hash"] == hashlib.sha256(sig).hexdigest()
    # body bytes retrievable from the stored ranges
    assert source[rec["body_start"] : rec["body_end"]] == b"return helper(x) * 2"
    # absent symbol -> None
    assert inspect_symbol(repo, "no_such_symbol") is None


def test_inspect_ambiguous(proj_nogit, state_dir):
    # two files define the same name_path; file=None must not silently pick
    (proj_nogit / "other.py").write_bytes(b"def helper(x):\n    return x\n")
    r = activate_repo(proj_nogit, state_dir=state_dir)
    index_repo(proj_nogit, r.graph)

    with pytest.raises(ValueError) as exc:
        inspect_symbol(r, "helper")
    message = str(exc.value)
    assert "pkg/core.py" in message
    assert "other.py" in message


def test_where(repo):
    hits = where(repo, "helper")
    assert len(hits) == 1
    assert hits[0]["file"] == "pkg/core.py"
    assert hits[0]["name_path"] == "helper"

    # last-segment match: "double" finds Calc/double
    hits = where(repo, "double")
    assert len(hits) == 1
    assert hits[0]["name_path"] == "Calc/double"


def test_uses(repo, fixture_sources):
    hits = uses(repo, "helper")

    assert {(h["file"], h["in_symbol"]) for h in hits} == {
        ("app.py", "main"),
        ("pkg/core.py", "Calc/double"),
    }
    by_file = {h["file"]: h for h in hits}
    app_src = fixture_sources["app.py"]
    core_src = fixture_sources["pkg/core.py"]
    h = by_file["app.py"]
    assert app_src[h["start_byte"] : h["end_byte"]] == b"helper(1)"
    h = by_file["pkg/core.py"]
    assert core_src[h["start_byte"] : h["end_byte"]] == b"helper(x)"


def test_impact_layers(chain_repo):
    # a -> b -> c: users-of-users of c, layered, deduplicated, sorted
    assert impact(chain_repo, "c", 3) == [["b"], ["a"]]


def test_impact_depth(chain_repo):
    assert impact(chain_repo, "c", 1) == [["b"]]


def test_search_fts(repo):
    results = search(repo, "help")

    assert results
    assert results[0]["name_path"] == "helper"


def test_diagnostics_syntax_error(proj_nogit, state_dir):
    (proj_nogit / "bad.py").write_bytes(b"def broken(:\nnonexistent()\n")
    r = activate_repo(proj_nogit, state_dir=state_dir)
    index_repo(proj_nogit, r.graph)

    d = diagnostics(r, "bad.py")

    assert d["parse_errors"]  # ranges via live reparse
    assert any(ref["target_name"] == "nonexistent" for ref in d["unresolved"])


def test_diagnostics_clean(repo):
    d = diagnostics(repo, "pkg/core.py")

    assert d["parse_errors"] == []
