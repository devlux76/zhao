"""MCP stdio server conformance — docs/specs/m2-tests.md §4 (m2.md §3.4,
including the "Resolved shapes (M2.2 red phase)" block).

Red-first: zhao.mcp_server does not exist yet, so the subprocess
``python -m zhao.mcp_server`` exits immediately ("No module named ...")
and the SDK client connection fails (mcp.shared.exceptions.MCPError:
"Connection closed", wrapped in an ExceptionGroup). Every test here drives
the REAL server over stdio with the official mcp SDK client; none imports
zhao.mcp_server, so the module stays collectable while it is absent.

Hermetic: each test spawns its own server subprocess with ZHAO_STATE_DIR
pointed at a fresh pytest tmp dir; the repo corpus is the M2 write-suite
fixture (m2.conftest.WRITE_SOURCES) written under tmp_path. No network, no
services, no writes outside tmp. The subprocess is ALWAYS reaped: the SDK's
stdio_client shutdown closes stdin, waits, then terminates/kills the whole
process tree on context exit (verified against mcp 2.3.0), and every test
runs connect→calls→teardown inside one asyncio.run so the async context
managers unwind even on assertion failure or timeout.

Isolation choice (flagged in the tester report): a FRESH server per test
rather than one module-scoped server. The contract demands it — the
no_active_repo cases need a server that has never activated; apply/undo/
reindex mutate disk + graph; re-activation switches the active handle. A
shared server would make these order-dependent and non-deterministic.

Ground truth is independent of the server: fixture bytes + the m1 live-tree
oracle for ranges, hashlib.sha256 of disk bytes for revisions, and probed
corpus totals (6 files / 12 symbols / 6 refs / 3 unresolved). The test
process NEVER opens a second Ladybug handle on the server's store (two
handles corrupt it — m2.conftest), so read-core shapes are asserted from
known values, not by re-running read.py against the live store.

Shape / argument assumptions (flagged in the tester report):
- Read-tool argument names follow read.py parameters ("Read tools map 1:1
  to read.py"), with ``path`` as the file argument (consistent with the
  pinned replace_body/undo/activate_repo shapes): outline{path},
  inspect{path,name_path}, diagnostics{path}, where{name}, uses{name_path},
  impact{name_path,depth}, search{query}. tool-surface.md §2 spells some of
  these target/pattern; the resolved block's "1:1 to read.py" wins.
- impact depth defaults to 3 (tool-surface.md §2) when omitted.
- The JSON payload is the first TextContent.text (structured_content is a
  fallback only).
- validation.errors ranges accept either {start_byte,end_byte} objects or
  [start,end] pairs; both must carry integer byte bounds.
- syntax_rejected carries validation at the top level of the refusal
  content (sibling of ``error``), with error.validation as a fallback.
- reindex returns the read.status fields {files,symbols,refs,unresolved,
  stale}.

Split for the repository's <=500-line rule: shared helpers in m2.mcp_util,
the mcp_env fixture in m2.conftest, and the write-surface cases (replace_body,
error taxonomy, undo, reindex/re-activation) in test_mcp_write.py. Test
bodies are unchanged from the tester's red suite.
"""

from pathlib import Path

import pytest

from m1.conftest import live_definitions
from m2.conftest import ARITH_BYTES
from m2.mcp_util import (
    EXPECTED_TOOLS,
    SYMBOL_KEYS,
    _sha,
    activate,
    connected,
    err,
    ok,
    run,
)


# --- initialize / tools/list ------------------------------------------------


def test_initialize_server_info_and_tools_capability(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, init):
            assert init.server_info is not None
            assert isinstance(init.server_info.name, str) and init.server_info.name
            assert init.capabilities.tools is not None

    run(body())


def test_tools_list_exact_set_and_descriptions(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            res = await session.list_tools()
            assert {t.name for t in res.tools} == EXPECTED_TOOLS
            for tool in res.tools:
                assert isinstance(tool.description, str) and tool.description.strip()
            rb = next(t for t in res.tools if t.name == "replace_body")
            desc = rb.description.lower()
            assert "preview" in desc and "apply" in desc
            check = next(t for t in res.tools if t.name == "check")
            assert check.annotations.read_only_hint is True

    run(body())


READ_TOOLS = {
    "check", "status", "outline", "inspect", "where", "uses",
    "impact", "search", "diagnostics", "read",
}


def test_only_read_tools_claim_read_only(mcp_env):
    """bug:e6ac1f6 — Codex exec (approval_policy=never) runs a tool unprompted
    only if it is readOnlyHint or the client grants it per tool. Read tools say
    so; activate_repo/reindex (may fetch FTS, delete index rows) and file
    writers claim nothing, so clients still ask unless configured."""

    async def body():
        async with connected(mcp_env.params) as (session, _):
            tools = {t.name: t for t in (await session.list_tools()).tools}
            for name in READ_TOOLS:
                assert tools[name].annotations.read_only_hint is True, name
            for name in EXPECTED_TOOLS - READ_TOOLS:
                a = tools[name].annotations
                assert a is None or (
                    a.read_only_hint is not True and a.destructive_hint is not False
                ), name

    run(body())


def test_check_can_be_called_without_an_active_repo(mcp_env, tmp_path):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            result = await ok(session, "check", {
                "repo_path": str(tmp_path), "files": ["../outside.py"],
            })
            assert result["ok"] is False and "invalid check path" in result["error"]
            assert result["checks"] == []

    run(body())


# --- activate / status ------------------------------------------------------


def test_activate_repo_returns_counts(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            p = await activate(session, mcp_env.root)
            assert set(p) == {
                "repo", "files", "symbols", "refs", "unresolved", "dynamic", "external", "stale",
            }
            assert Path(p["repo"]) == mcp_env.root
            assert p["files"] > 0
            # obj.method() is dynamic, not unresolved (#171)
            assert (p["files"], p["symbols"], p["refs"], p["unresolved"] + p["dynamic"]) == (6, 12, 6, 3)
            assert p["stale"] == []

    run(body())


def test_status_after_activation_surface_1(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "status", {})
            assert {"files", "symbols", "refs", "unresolved", "stale"} <= set(p)
            assert p["surface"] == 1
            assert Path(p["repo"]) == mcp_env.root
            assert p["files"] == 6 and p["symbols"] == 12
            assert p["stale"] == []

    run(body())


def test_status_before_activation_empty_not_error(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            p = await ok(session, "status", {})  # honest empty state, NOT an error
            assert p["repo"] is None
            assert p["files"] == 0 and p["symbols"] == 0
            assert p["refs"] == 0 and p["unresolved"] == 0
            assert p["stale"] == []
            assert p["surface"] == 1

    run(body())


@pytest.mark.parametrize(
    "name,args",
    [
        ("outline", {"path": "arith.py"}),
        ("where", {"name": "add"}),
        ("search", {"query": "help"}),
        ("diagnostics", {"path": "arith.py"}),
        ("replace_body", {"path": "arith.py", "name_path": "add", "code": "return a - b"}),
        ("undo", {"path": "arith.py"}),
        ("reindex", {}),
    ],
)
def test_no_active_repo_before_activation(mcp_env, name, args):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            e = await err(session, name, args)  # no activate_repo first
            assert e["code"] == "no_active_repo"
            assert isinstance(e.get("message"), str) and e["message"]

    run(body())


# --- read round-trips (file-scoped reads wrap revision) ---------------------


def test_outline_wraps_revision(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "outline", {"path": "arith.py"})
            assert set(p) == {"file", "revision", "symbols"}
            assert p["file"] == "arith.py"
            assert p["revision"] == _sha((mcp_env.root / "arith.py").read_bytes())
            syms = p["symbols"]
            assert [s["name_path"] for s in syms] == ["add", "sub"]
            assert all(SYMBOL_KEYS <= set(s) for s in syms)
            bs, be = live_definitions(ARITH_BYTES)["add"][0][2:]
            assert (syms[0]["body_start"], syms[0]["body_end"]) == (bs, be)

    run(body())


def test_inspect_wraps_revision(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "inspect", {"path": "arith.py", "name_path": "add"})
            assert SYMBOL_KEYS <= set(p)
            assert "revision" in p
            assert p["name_path"] == "add" and p["file"] == "arith.py"
            assert p["kind"] == "function"
            assert p["revision"] == _sha((mcp_env.root / "arith.py").read_bytes())
            bs, be = live_definitions(ARITH_BYTES)["add"][0][2:]
            assert (p["body_start"], p["body_end"]) == (bs, be)

    run(body())


def test_diagnostics_wraps_revision(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "diagnostics", {"path": "arith.py"})
            assert {"parse_errors", "unresolved", "revision"} <= set(p)
            assert p["parse_errors"] == [] and p["unresolved"] == []
            assert p["revision"] == _sha((mcp_env.root / "arith.py").read_bytes())

    run(body())


def test_where_keeps_list_shape(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "where", {"name": "add"})
            assert isinstance(p, list) and len(p) == 1
            assert SYMBOL_KEYS <= set(p[0])
            assert p[0]["file"] == "arith.py" and p[0]["name_path"] == "add"
            assert "revision" not in p[0]  # cross-file list shape, no revision

    run(body())


def test_uses_keeps_list_shape(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "uses", {"name_path": "add"})
            assert isinstance(p, list)
            assert {(h["file"], h["in_symbol"]) for h in p} == {("caller.py", "use_add")}
            assert all({"file", "in_symbol", "start_byte", "end_byte"} <= set(h) for h in p)

    run(body())


def test_impact_keeps_list_shape(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "impact", {"name_path": "add", "depth": 3})
            assert isinstance(p, list)
            assert p == [["use_add"]]

    run(body())


def test_search_keeps_list_shape(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "search", {"query": "help"})
            assert isinstance(p, list) and len(p) > 0
            assert "helper" in {h["name_path"] for h in p}
            assert all("score" in h for h in p)

    run(body())


def test_read_tool_returns_content_and_revision(mcp_env):
    async def body():
        async with connected(mcp_env.params) as (session, _):
            await activate(session, mcp_env.root)
            p = await ok(session, "read", {"path": "arith.py"})
            data = (mcp_env.root / "arith.py").read_bytes()
            assert p["path"] == "arith.py"
            assert p["content"] == data.decode()
            assert p["revision"] == _sha(data)

            preview = await ok(session, "text_edit", {
                "path": "arith.py",
                "find": "return a + b",
                "replace": "return a - b",
                "revision": p["revision"],
            })
            assert preview["ok"] is True

            e = await err(session, "text_edit", {
                "path": "arith.py",
                "find": "return a + b",
                "replace": "return a - b",
                "revision": "0" * 64,
            })
            assert e["code"] == "stale_revision"

    run(body())
