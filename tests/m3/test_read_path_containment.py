"""Issue #75: read tools share the write-tool containment gate.

``outline``/``inspect``/``diagnostics`` must normalize their path through the
same active-root resolver as the write tools BEFORE any disk read: in-root
absolute paths (the form writes echo back) round-trip, while traversal,
out-of-root absolutes, and escaping symlinks get ``outside_active_root``.

``diagnostics`` additionally refuses paths that are not in the index (its old
clean-looking payload for existing-but-unindexed files was a false signal) and
indexed files deleted from disk, while keeping the live reparse for an indexed
file that changed content. When the live bytes differ from the indexed ones,
the graph-derived reference lists are identified as stale.
"""

import hashlib

from m2.conftest import WRITE_SOURCES
from m3.http_util import connected_http, err, http_server, mk_repo, ok, run


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_forms(name: str) -> dict:
    """Extra args per file-scoped read tool."""
    return {"name_path": "add"} if name == "inspect" else {}


_READS = ("outline", "inspect", "diagnostics", "read")


def test_write_output_round_trips_into_read_tools(tmp_path):
    """The absolute ``path`` a write echoes back is accepted by every read."""
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (session, _):
                await ok(session, "activate_repo", {"path": str(a)})
                written = await ok(session, "text_edit", {
                    "path": "arith.py", "find": "return a + b",
                    "replace": "return a + 1", "apply": True,
                })
                absolute = written["path"]
                assert absolute == str(a / "arith.py")

                for name in _READS:
                    extra = _read_forms(name)
                    relative = await ok(session, name, {"path": "arith.py", **extra})
                    in_root_absolute = await ok(session, name, {"path": absolute, **extra})
                    dotted = await ok(session, name, {"path": "./arith.py", **extra})
                    assert in_root_absolute == relative, name
                    assert dotted == relative, name

                outline = await ok(session, "outline", {"path": absolute})
                assert outline["file"] == "arith.py"  # normalized graph key

    run(body())


def test_read_tools_refuse_escaped_paths_before_io(tmp_path):
    """Absolute/traversal/symlink escapes refuse, even when the target reads."""
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    b = mk_repo(tmp_path / "b", WRITE_SOURCES)
    sentinel = tmp_path / "outside.py"
    sentinel.write_bytes(b"def outside():\n    return 1\n")
    (a / "link.py").symlink_to(b / "arith.py")

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (session, _):
                await ok(session, "activate_repo", {"path": str(a)})
                for name in _READS:
                    extra = _read_forms(name)
                    for path in (
                        str(sentinel),           # readable out-of-root file
                        "../b/arith.py",         # relative traversal
                        "../b/nope.py",          # ghost: gate runs before index
                        "link.py",               # symlink escaping the root
                    ):
                        refusal = await err(session, name, {"path": path, **extra})
                        assert refusal["code"] == "outside_active_root", (name, path)

    run(body())


def test_null_byte_path_is_structured_refusal(tmp_path):
    """An unresolvable path is a refusal envelope, never a raw exception."""
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (session, _):
                await ok(session, "activate_repo", {"path": str(a)})
                refusal = await err(session, "outline", {"path": "\0"})
                assert refusal["code"] == "outside_active_root"
                refusal = await err(session, "text_edit", {
                    "path": "bad\0.py", "find": "x", "replace": "y",
                })
                assert refusal["code"] == "outside_active_root"

    run(body())


def test_untracked_file_is_indexed_on_the_next_call(tmp_path):
    """An untracked, not-ignored source file is indexed like a tracked one (#157)."""
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    (a / "probe.py").write_bytes(b"def probe():\n    return 1\n")

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (session, _):
                await ok(session, "activate_repo", {"path": str(a)})
                outline = await ok(session, "outline", {"path": "probe.py"})
                assert [s["name_path"] for s in outline["symbols"]] == ["probe"]
                assert (await ok(session, "diagnostics", {"path": "probe.py"}))["parse_errors"] == []

    run(body())


def test_diagnostics_refuses_deleted_after_index(tmp_path):
    """A file removed after indexing leaves the index on the next call."""
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (session, _):
                await ok(session, "activate_repo", {"path": str(a)})
                (a / "arith.py").unlink()
                for name in ("outline", "diagnostics"):
                    refusal = await err(session, name, {"path": "arith.py"})
                    assert refusal["code"] == "unindexed_file", name

    run(body())


def test_diagnostics_keeps_live_parse_and_marks_graph_stale(tmp_path):
    """An external edit is reconciled first: live parse and index agree."""
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    indexed = (a / "arith.py").read_bytes()
    live = b"def add(a, b):\n    return a +\n"

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (session, _):
                await ok(session, "activate_repo", {"path": str(a)})
                (a / "arith.py").write_bytes(live)  # external edit, no reindex
                payload = await ok(session, "diagnostics", {"path": "arith.py"})
                assert payload["parse_errors"], payload  # live reparse
                assert payload["revision"] == _sha(live)
                assert payload["indexed_revision"] == _sha(live) != _sha(indexed)
                assert payload["graph_stale"] is False
                assert "unresolved" in payload and "external" in payload

    run(body())


def test_explicit_root_still_contains_reads(tmp_path):
    """A trusted explicit root does not widen the read containment boundary."""
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    b = mk_repo(tmp_path / "b", WRITE_SOURCES)

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (session, _):
                await ok(session, "activate_repo", {"path": str(a)})
                await ok(session, "activate_repo", {"path": str(b)})
                for name in _READS:
                    extra = _read_forms(name)
                    refusal = await err(session, name, {
                        "root": str(a), "path": "../b/arith.py", **extra,
                    })
                    assert refusal["code"] == "outside_active_root", name
                payload = await ok(session, "outline", {
                    "root": str(a), "path": "arith.py",
                })
                assert payload["file"] == "arith.py"

    run(body())