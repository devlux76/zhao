"""read.py contract tests — docs/specs/m1-tests.md §7 (m1.md §3.6).

All read functions are pure reads over an activated Repo; indexing is done
explicitly in fixtures (activate_repo must NOT auto-index).
"""

import hashlib

import pytest

from zhao.indexer import index_repo
from zhao.read import (
    activate_repo,
    diagnostics,
    impact,
    inspect_symbol,
    outline,
    read_file,
    search,
    status,
    uses,
    where,
)
from zhao.state import repo_store_dir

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
    # obj.method() is not statically resolvable: it is reported as dynamic,
    # not as a broken (unresolved) call (v1 usage audit, #171).
    assert st["unresolved"] + st["dynamic"] == ground_truth["totals"]["unresolved"]
    assert st["dynamic"] == 1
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


def test_where_elixir_bare_name_and_module_tail(tmp_path):
    # regression bug:4558b2a — where() found nothing for a bare Elixir name:
    # the last "/" segment is the arity, and dotted modules are one segment.
    root = tmp_path / "ex"
    (root / "lib").mkdir(parents=True)
    (root / "lib" / "follow_through.ex").write_bytes(
        b"defmodule Acme.FollowThrough do\n"
        b"  def sweep(x), do: x\n"
        b"  def sweep(x, y), do: {x, y}\n"
        b"  defp tail(v), do: v\n"
        b"end\n"
        b"\n"
        b"defmodule Deep.Nested.FollowThrough do\n"
        b"  def go, do: 1\n"
        b"end\n"
        b"\n"
        b"defmodule FollowThrough do\n"
        b"  def run, do: 2\n"
        b"end\n"
    )
    r = activate_repo(root, state_dir=tmp_path / "state")
    index_repo(root, r.graph)

    # bare function name returns every arity, in file order
    hits = where(r, "sweep")
    assert [h["name_path"] for h in hits] == [
        "Acme.FollowThrough/sweep/1",
        "Acme.FollowThrough/sweep/2",
    ]

    # bare defp name matches too
    assert [h["name_path"] for h in where(r, "tail")] == [
        "Acme.FollowThrough/tail/1"
    ]

    # explicit arity queries keep their exact semantics (arity stays distinct)
    assert [h["name_path"] for h in where(r, "sweep/2")] == [
        "Acme.FollowThrough/sweep/2"
    ]
    assert where(r, "sweep/3") == []

    # bare module tail matches every dotted module; the exact name_path ranks
    # first; function symbols of those modules are NOT swept in
    hits = where(r, "FollowThrough")
    # exact ranks first; the two dotted tails follow in file order
    assert [h["name_path"] for h in hits] == [
        "FollowThrough",
        "Acme.FollowThrough",
        "Deep.Nested.FollowThrough",
    ]

    # full name_path still works
    assert [h["name_path"] for h in where(r, "Acme.FollowThrough")] == [
        "Acme.FollowThrough"
    ]


def test_where_arity_suffixed_pack_generic(tmp_path):
    # bug:4558b2a acceptance: the bare-name rule is the generic trailing
    # all-digit-segment rule (docs/specs/elixir-pack.md §8), not Elixir-keyed.
    # No second arity-suffixed pack is merged yet, so feed name_paths through
    # the public write API exactly as such a pack would store them.
    from zhao.graph import replace_file
    from zhao.packs import ExtractedSymbol

    root = tmp_path / "synth"
    root.mkdir()
    r = activate_repo(root, state_dir=tmp_path / "synth-state")
    syms = [
        ExtractedSymbol("Widget/each/1", "method", 0, 10, 5, 10),
        ExtractedSymbol("Widget/each/2", "method", 20, 30, 25, 30),
        ExtractedSymbol("Cart.Addon", "module", 40, 50, 45, 50),
        ExtractedSymbol("Plain", "class", 60, 70, 65, 70),
        ExtractedSymbol("v2/model/load", "method", 80, 90, 85, 90),
    ]
    replace_file(
        r.graph, "lib/widget.rb", "ruby", hashlib.sha256(b"x").hexdigest(), 0,
        syms, [], [], lambda p, ref: None,
    )

    assert {h["name_path"] for h in where(r, "each")} == {
        "Widget/each/1",
        "Widget/each/2",
    }
    assert [h["name_path"] for h in where(r, "each/1")] == ["Widget/each/1"]
    assert [h["name_path"] for h in where(r, "Addon")] == ["Cart.Addon"]
    assert [h["name_path"] for h in where(r, "Plain")] == ["Plain"]
    # a digit-bearing non-arity segment must NOT trigger the arity rule:
    # "load" is a name, "v2" never matches as an arity-scope head here
    assert [h["name_path"] for h in where(r, "load")] == ["v2/model/load"]
    assert where(r, "model") == []  # middle scope: not a bare name/tail


def test_uses_elixir_bare_name_covers_all_arities(tmp_path):
    # _matching_symbols is shared by where and uses: a bare Elixir name in
    # uses() must collect the call sites of every arity, none invented.
    root = tmp_path / "ex2"
    (root / "lib").mkdir(parents=True)
    (root / "lib" / "a.ex").write_bytes(
        b"defmodule A do\n"
        b"  def f(x), do: x\n"
        b"  def f(x, y), do: {x, y}\n"
        b"  def g, do: f(1)\n"
        b"  def h, do: f(1, 2)\n"
        b"end\n"
    )
    r = activate_repo(root, state_dir=tmp_path / "state2")
    index_repo(root, r.graph)
    bare = uses(r, "f")
    exact = uses(r, "A/f/1") + uses(r, "A/f/2")
    assert {(h["file"], h["start_byte"]) for h in bare} == {
        (h["file"], h["start_byte"]) for h in exact
    }
    assert len(bare) >= 2  # resolution sanity: both arities have call sites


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


def test_read_file_returns_plain_content_and_revision(repo):
    data = (repo.root / "pkg/core.py").read_bytes()
    out = read_file(repo, "pkg/core.py")

    assert out["path"] == "pkg/core.py"
    assert out["content"] == data.decode()
    assert out["revision"] == hashlib.sha256(data).hexdigest()
    assert out["offset"] == 1
    assert out["limit"] == 200
    assert out["total_lines"] == len(data.decode().split("\n"))
    assert out["returned_lines"] == out["total_lines"]
    assert out["truncated"] is False
    assert out["next_offset"] is None
    assert out["size"] == len(data)


def test_read_file_pages_with_offset_and_limit(repo):
    lines = (repo.root / "pkg/core.py").read_bytes().decode().split("\n")

    first = read_file(repo, "pkg/core.py", offset=1, limit=2)
    assert first["returned_lines"] == 2
    assert first["truncated"] is True
    assert first["next_offset"] == 3
    assert first["content"] == "\n".join(lines[:2])

    second = read_file(repo, "pkg/core.py", offset=first["next_offset"], limit=2)
    assert second["offset"] == 3
    assert second["content"] == "\n".join(lines[2:4])
    assert second["content"].startswith(lines[2])


def test_read_file_reads_unindexed_text(repo):
    note = repo.root / "README.md"
    note.write_text("# Notes\n\nPlain text.\n", encoding="utf-8")

    out = read_file(repo, "README.md")

    # Not indexed (and not even git-tracked): read never consults the index.
    assert out["content"] == "# Notes\n\nPlain text.\n"
    assert out["revision"] == hashlib.sha256(note.read_bytes()).hexdigest()


def test_read_file_refuses_missing_directory_and_binary(repo):
    assert read_file(repo, "missing.py") == "missing_file"
    assert read_file(repo, "pkg") == "not_a_file"

    blob = repo.root / "blob.bin"
    blob.write_bytes(b"abc\x00def")
    assert read_file(repo, "blob.bin") == "binary_file"


def test_read_file_keeps_crlf_bytes(repo):
    data = b"alpha\r\nbeta\r\n"
    (repo.root / "crlf.txt").write_bytes(data)

    out = read_file(repo, "crlf.txt")

    assert out["content"] == data.decode()
    assert "\r" in out["content"]
    assert out["revision"] == hashlib.sha256(data).hexdigest()
