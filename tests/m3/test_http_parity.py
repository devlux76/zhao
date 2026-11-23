"""M3.4 transport parity + HTTP entry — docs/specs/m3-tests.md §4 rows 1–4
(m3.md §3.4).

Red-first: the current ``main()`` ignores argv and runs stdio only, so
``python -m glyphon.mcp_server --http ...`` starts a STDIO server and NOTHING
binds the HTTP port (probed: connection refused). Every HTTP leg here therefore
fails at connect — a clean, timeout-bounded CONNECTION red, never a hang. The
stdio legs for the frozen read/replace_body requests still succeed, so those
parity cases fail specifically on the HTTP side. The 17-tool surface assertion
over stdio is a BEHAVIORAL red (12 tools today). Shared helpers: m3.http_util.

Parity strategy (flagged): two equivalent fresh fixtures per case (identical
bytes, distinct roots + state dirs), one per transport; payloads compared
byte-for-byte after normalizing ONLY the absolute repo root and the random uuid4
batch_id (both differ across any two fresh fixtures). Fresh server per transport
per case. Hermetic: GLYPHON_STATE_DIR -> tmp, loopback only, free port per server,
subprocess always reaped.
"""

import json

from m2.conftest import WRITE_SOURCES
from m3.http_util import (
    EXPECTED_TOOLS_17,
    activate,
    connected,
    connected_http,
    err,
    http_server,
    http_session,
    mk_repo,
    ok,
    parity_check,
    run,
    stdio_params,
)
from m3.rename_util import CLEAN_SOURCES, COLLIDE_DEF_SOURCES, GETATTR_SOURCES
from m3.write_ops_util import BATCH_OPS, MUL_CODE

STALE = "0" * 64


# --- initialize / tools/list (m3-tests §4 row 1) -----------------------------


def test_stdio_surface_tool_set_is_17(tmp_path):
    """Behavioral red: the surface extension must add 5 tools to the frozen 12."""
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    params = stdio_params(root, tmp_path / "state", tmp_path)

    async def body():
        async with connected(params) as (session, _):
            res = await session.list_tools()
            assert {t.name for t in res.tools} == EXPECTED_TOOLS_17

    run(body())


def test_http_initialize_server_info_and_tools_capability(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as session:
            init = await session.initialize()
            assert init.server_info is not None
            assert isinstance(init.server_info.name, str) and init.server_info.name
            assert init.capabilities.tools is not None

    run(body())


def test_http_tools_list_17_and_descriptions(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as session:
            res = await session.list_tools()
            assert {t.name for t in res.tools} == EXPECTED_TOOLS_17
            for tool in res.tools:
                assert isinstance(tool.description, str) and tool.description.strip()

    run(body())


def test_tools_list_parity_stdio_http(tmp_path):
    """Same factory ⇒ byte-identical tool schemas (name/description/inputSchema)."""
    root_s = mk_repo(tmp_path / "s", WRITE_SOURCES)
    root_h = mk_repo(tmp_path / "h", WRITE_SOURCES)
    params_s = stdio_params(root_s, tmp_path / "ss", tmp_path)

    async def body():
        async with connected(params_s) as (s_sess, _):
            s_tools = {t.name: t.model_dump(mode="json") for t in (await s_sess.list_tools()).tools}
        with http_server(root_h, tmp_path / "hs", tmp_path) as hs:
            async with connected_http(hs.url) as (h_sess, _):
                h_tools = {t.name: t.model_dump(mode="json") for t in (await h_sess.list_tools()).tools}
        assert set(s_tools) == EXPECTED_TOOLS_17
        assert json.dumps(s_tools, sort_keys=True) == json.dumps(h_tools, sort_keys=True)

    run(body())


# --- parity matrix: read tools (stdio leg passes, HTTP leg connects-red) -----


def test_parity_read_tools(tmp_path):
    parity_check(tmp_path, WRITE_SOURCES, [
        ("outline", {"path": "arith.py"}),
        ("inspect", {"path": "arith.py", "name_path": "add"}),
        ("where", {"name": "add"}),
        ("uses", {"name_path": "add"}),
        ("impact", {"name_path": "add", "depth": 3}),
        ("search", {"query": "help"}),
        ("diagnostics", {"path": "arith.py"}),
        ("status", {}),
    ], label="read")


def test_parity_replace_body_preview_apply(tmp_path):
    parity_check(tmp_path, WRITE_SOURCES, [
        ("replace_body", {"path": "arith.py", "name_path": "add",
                          "code": "return a - b", "apply": False}),
        ("replace_body", {"path": "arith.py", "name_path": "add",
                          "code": "return a - b", "apply": True}),
        ("undo", {"path": "arith.py", "apply": False}),
        ("undo", {"path": "arith.py", "apply": True}),
    ], label="replace")


def test_parity_refusals(tmp_path):
    parity_check(tmp_path, WRITE_SOURCES, [
        ("replace_body", {"path": "arith.py", "name_path": "nope", "code": "return 1"}),
        ("replace_body", {"path": "dupe.py", "name_path": "twin", "code": "return 9"}),
        ("replace_body", {"path": "arith.py", "name_path": "add",
                          "code": "return a - b", "revision": STALE}),
        ("replace_body", {"path": "arith.py", "name_path": "add", "code": "return +"}),
        ("replace_body", {"path": "not_in_graph.py", "name_path": "x", "code": "return 1"}),
    ], label="refusal")


# --- parity matrix: the NEW tools (preview + apply + refusal) ----------------


def test_parity_insert_adjacent(tmp_path):
    parity_check(tmp_path, WRITE_SOURCES, [
        ("insert_adjacent", {"path": "arith.py", "name_path": "add",
                             "position": "after", "code": MUL_CODE, "apply": False}),
        ("insert_adjacent", {"path": "arith.py", "name_path": "add",
                             "position": "after", "code": MUL_CODE, "apply": True}),
        # new def named `add` already exists at module scope ⇒ collision
        ("insert_adjacent", {"path": "arith.py", "name_path": "sub", "position": "after",
                             "code": "def add(a, b):\n    return 0\n", "apply": False}),
    ], label="insert")


def test_parity_delete(tmp_path):
    parity_check(tmp_path, WRITE_SOURCES, [
        ("delete", {"path": "arith.py", "name_path": "add", "apply": False}),  # has_callers
        ("delete", {"path": "arith.py", "name_path": "sub", "apply": False}),  # clean preview
        ("delete", {"path": "arith.py", "name_path": "sub", "apply": True}),   # no callers
    ], label="delete")


def test_parity_text_edit(tmp_path):
    parity_check(tmp_path, WRITE_SOURCES, [
        ("text_edit", {"path": "arith.py", "find": "return a",
                       "replace": "return a", "apply": False}),  # ambiguous_match
        ("text_edit", {"path": "arith.py", "find": "return a + b",
                       "replace": "return a - b", "apply": False}),  # unique preview
        ("text_edit", {"path": "arith.py", "find": "return a + b",
                       "replace": "return a - b", "apply": True}),  # unique apply
        ("text_edit", {"path": "arith.py", "find": "no_such_text_xyz",
                       "replace": "x", "apply": False}),  # unknown_target
    ], label="textedit")


def test_parity_apply_batch(tmp_path):
    parity_check(tmp_path, WRITE_SOURCES, [
        ("apply_batch", {"path": "arith.py", "ops": BATCH_OPS, "apply": False}),
        ("apply_batch", {"path": "arith.py", "ops": BATCH_OPS, "apply": True}),
        # two replace_body ops claim the same symbol range ⇒ batch_conflict
        ("apply_batch", {"path": "arith.py", "ops": [
            {"op": "replace_body", "name_path": "add", "code": "return 1"},
            {"op": "replace_body", "name_path": "add", "code": "return 2"},
        ], "apply": False}),
    ], label="batch")


def test_parity_rename_clean(tmp_path):
    parity_check(tmp_path, CLEAN_SOURCES, [
        ("rename", {"path": "arith.py", "name_path": "add",
                    "new_name": "triple", "apply": False}),
        ("rename", {"path": "arith.py", "name_path": "add",
                    "new_name": "triple", "apply": True}),
    ], label="rename")


def test_parity_rename_collision(tmp_path):
    parity_check(tmp_path, COLLIDE_DEF_SOURCES, [
        ("rename", {"path": "arith.py", "name_path": "add",
                    "new_name": "sub", "apply": False}),
    ], label="rename_collide")


def test_parity_rename_scope_uncertain(tmp_path):
    parity_check(tmp_path, GETATTR_SOURCES, [
        ("rename", {"path": "arith.py", "name_path": "add",
                    "new_name": "triple", "apply": False}),  # strict default ⇒ refuse
        ("rename", {"path": "arith.py", "name_path": "add",
                    "new_name": "triple", "apply": True}),
    ], label="rename_uncertain")


# --- HTTP error taxonomy (m3-tests §4 row 3) ---------------------------------


def test_http_error_taxonomy_envelopes(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as session:
            await activate(session, root)
            e = await err(session, "replace_body",
                          {"path": "arith.py", "name_path": "nope", "code": "return 1"})
            assert e["code"] == "unknown_target" and e["message"]
            e = await err(session, "replace_body",
                          {"path": "dupe.py", "name_path": "twin", "code": "return 9"})
            assert e["code"] == "ambiguous_target" and len(e["candidates"]) >= 2
            e = await err(session, "replace_body",
                          {"path": "arith.py", "name_path": "add",
                           "code": "return a - b", "revision": STALE})
            assert e["code"] == "stale_revision" and e["candidates"]

    run(body())


# --- one active repo / re-activation discipline (m3-tests §4 row 4) ----------


def test_http_no_active_repo_before_activation(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as session:
            for name, args in [("outline", {"path": "arith.py"}),
                               ("replace_body", {"path": "arith.py", "name_path": "add",
                                                 "code": "return 1"}),
                               ("reindex", {})]:
                e = await err(session, name, args)
                assert e["code"] == "no_active_repo" and e["message"]

    run(body())


def test_http_reactivation_closes_handle_and_switches_repo(tmp_path):
    root = mk_repo(tmp_path / "proj", WRITE_SOURCES)
    root2 = mk_repo(tmp_path / "proj2", {"solo.py": b"def solo():\n    return 0\n"})

    async def body():
        async with http_session(root, tmp_path / "state", tmp_path) as session:
            a = await activate(session, root)
            assert a["files"] == 6
            a2 = await activate(session, root)  # same store: must close prior handle
            assert a2["files"] == 6
            assert len(await ok(session, "where", {"name": "add"})) == 1
            b = await activate(session, root2)  # switch repo
            assert b["files"] == 1
            st = await ok(session, "status", {})
            assert st["files"] == 1

    run(body())
