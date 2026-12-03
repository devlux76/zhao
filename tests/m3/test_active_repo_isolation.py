"""Issue #57: the active repo is per MCP connection, not per process.

Two clients on ONE streamable-HTTP server each activate their own worktree; an
edit from session 1 must write only under session 1's root, an edit aimed
outside that root must be refused with a structured ``outside_active_root``
error, and undo must stay per root.

The fixture writes the SAME relative file (``arith.py``) into both repos, so a
process-global active root would land session 1's edit in repo B.
"""

from m2.conftest import WRITE_SOURCES
from m3.http_util import connected_http, err, http_server, mk_repo, ok, run

_OLD = "return a + b"
_SUB_OLD = "return a - b"
_SUB_NEW = "return a - 2"


def _pre(root):
    return {f: (root / f).read_bytes() for f in ("arith.py", "caller.py")}


def test_two_sessions_edit_only_their_own_root(tmp_path):
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    b = mk_repo(tmp_path / "b", WRITE_SOURCES)
    pre_b = _pre(b)

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (s1, _):
                async with connected_http(hs.url) as (s2, _):
                    await ok(s1, "activate_repo", {"path": str(a)})
                    await ok(s2, "activate_repo", {"path": str(b)})

                    # status names this caller's repo; roots lists only THIS
                    # connection's roots, never another session's (#172).
                    st1 = await ok(s1, "status", {})
                    st2 = await ok(s2, "status", {})
                    assert st1["repo"] == str(a) and st2["repo"] == str(b)
                    assert st1["roots"] == [str(a)]
                    assert st2["roots"] == [str(b)]

                    # Interleaved: s1, s2, s1 again.
                    r1 = await ok(s1, "text_edit", {
                        "path": "arith.py", "find": _OLD, "replace": "return a + 1",
                        "apply": True,
                    })
                    assert r1["path"] == str(a / "arith.py")  # absolute echo
                    r2 = await ok(s2, "replace_body", {
                        "path": "arith.py", "name_path": "sub",
                        "code": "return a - 2", "apply": True,
                    })
                    assert r2["path"] == str(b / "arith.py")
                    r3 = await ok(s1, "text_edit", {
                        "path": "arith.py", "find": "return a + 1",
                        "replace": "return a + 2", "apply": True,
                    })
                    assert r3["path"] == str(a / "arith.py")

                    a_bytes = (a / "arith.py").read_bytes()
                    b_bytes = (b / "arith.py").read_bytes()
                    assert b"return a + 2" in a_bytes  # s1's second edit
                    assert b"def sub(a, b):\n    return a - 2" in b_bytes
                    assert b"return a - 2" not in a_bytes  # s2 leak
                    assert b"return a + 2" not in b_bytes  # s1 leak
                    assert (b / "caller.py").read_bytes() == pre_b["caller.py"]

    run(body())


def test_edit_outside_activated_root_is_refused(tmp_path):
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    b = mk_repo(tmp_path / "b", WRITE_SOURCES)
    pre_b = _pre(b)

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (s, _):
                await ok(s, "activate_repo", {"path": str(a)})
                # Absolute path into another worktree.
                e = await err(s, "text_edit", {
                    "path": str(b / "arith.py"), "find": _OLD, "replace": "return 1",
                    "apply": True,
                })
                assert e["code"] == "outside_active_root"
                # Relative traversal out of the activated root.
                e = await err(s, "replace_body", {
                    "path": "../b/arith.py", "name_path": "add",
                    "code": "return 0", "apply": True,
                })
                assert e["code"] == "outside_active_root"
                # Symlink inside the root pointing at another worktree.
                (a / "link.py").symlink_to(b / "arith.py")
                e = await err(s, "text_edit", {
                    "path": "link.py", "find": _OLD, "replace": "return 1",
                    "apply": True,
                })
                assert e["code"] == "outside_active_root"
                # Undo is an edit op too.
                e = await err(s, "undo", {"path": "../b/arith.py", "apply": True})
                assert e["code"] == "outside_active_root"
                assert _pre(b) == pre_b  # zero mutation

    run(body())


def test_shared_connection_requires_explicit_root(tmp_path):
    """The reported incident: two logical agents over ONE stdio-like connection.

    A second activate_repo cannot distinguish them silently: unnamed edits are
    refused with ambiguous_root, and root=<repo> binds each call to its own tree.
    """
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    b = mk_repo(tmp_path / "b", WRITE_SOURCES)
    pre_b = _pre(b)["arith.py"]

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (s, _):
                await ok(s, "activate_repo", {"path": str(a)})
                await ok(s, "activate_repo", {"path": str(b)})
                st = await ok(s, "status", {})
                assert st["repo"] == str(b)  # last activation
                assert st["roots"] == sorted([str(a), str(b)])

                e = await err(s, "text_edit", {
                    "path": "arith.py", "find": _OLD,
                    "replace": "return 1", "apply": True,
                })
                assert e["code"] == "ambiguous_root"
                assert e["roots"] == sorted([str(a), str(b)])
                assert (b / "arith.py").read_bytes() == pre_b  # zero mutation

                ra = await ok(s, "text_edit", {
                    "root": str(a), "path": "arith.py", "find": _OLD,
                    "replace": "return a + 1", "apply": True,
                })
                assert ra["path"] == str(a / "arith.py")
                rb = await ok(s, "text_edit", {
                    "root": str(b), "path": "arith.py", "find": _SUB_OLD,
                    "replace": "return a - 2", "apply": True,
                })
                assert rb["path"] == str(b / "arith.py")
                assert b"return a + 1" in (a / "arith.py").read_bytes()
                assert b"return a - 2" in (b / "arith.py").read_bytes()
                assert b"return a - 2" not in (a / "arith.py").read_bytes()
                # Explicit root still cannot escape that root.
                e = await err(s, "text_edit", {
                    "root": str(a), "path": "../b/arith.py", "find": _OLD,
                    "replace": "return 1", "apply": True,
                })
                assert e["code"] == "outside_active_root"

    run(body())


def test_undo_is_per_root(tmp_path):
    a = mk_repo(tmp_path / "a", WRITE_SOURCES)
    b = mk_repo(tmp_path / "b", WRITE_SOURCES)
    pre_a = _pre(a)["arith.py"]
    pre_b = _pre(b)["arith.py"]

    async def body():
        with http_server(a, tmp_path / "state", tmp_path) as hs:
            async with connected_http(hs.url) as (s1, _):
                async with connected_http(hs.url) as (s2, _):
                    await ok(s1, "activate_repo", {"path": str(a)})
                    await ok(s2, "activate_repo", {"path": str(b)})
                    await ok(s1, "text_edit", {
                        "path": "arith.py", "find": _OLD,
                        "replace": "return a + 1", "apply": True,
                    })
                    await ok(s2, "text_edit", {
                        "path": "arith.py", "find": _SUB_OLD,
                        "replace": _SUB_NEW, "apply": True,
                    })
                    b_edited = (b / "arith.py").read_bytes()

                    u1 = await ok(s1, "undo", {"path": "arith.py", "apply": True})
                    assert u1["path"] == str(a / "arith.py")
                    assert (a / "arith.py").read_bytes() == pre_a
                    # s1's undo never touches B, whose edit is still present.
                    assert (b / "arith.py").read_bytes() == b_edited

                    u2 = await ok(s2, "undo", {"path": "arith.py", "apply": True})
                    assert u2["path"] == str(b / "arith.py")
                    assert (b / "arith.py").read_bytes() == pre_b

    run(body())