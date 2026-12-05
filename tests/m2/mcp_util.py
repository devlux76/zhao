"""Shared helpers for the M2.2 MCP conformance tests (m2-tests.md §4).

Split out of test_mcp_server.py for the repository's <=500-line rule; the
test bodies are unchanged. Drives the REAL server over stdio with the
official mcp SDK client (2.x); no zhao.mcp_server import, so the suite
stays collectable while the server module is absent (red-first).
"""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager

from mcp import ClientSession
from mcp.client.stdio import stdio_client

TIMEOUT = 30  # seconds; red is a clean failure, never a hang

EXPECTED_TOOLS = {
    "activate_repo", "status", "outline", "inspect", "where", "uses",
    "impact", "search", "diagnostics", "replace_body", "undo",
    "read", "reindex",
    # M3.4 additive surface extension (m3.md §3.4; surface:1 unchanged —
    # additive tools are non-breaking). Expectation updated by orchestrator
    # decision when M3.4 landed; the exact-set assertion rigor is unchanged.
    "insert_adjacent", "delete", "text_edit", "apply_batch", "rename", "check",
    "create_file", "read",  # additive: create a NEW file through the journal
}
SYMBOL_KEYS = {
    "id", "file", "name_path", "kind", "start_byte", "end_byte",
    "body_start", "body_end", "sig_hash", "body_status",
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run(coro):
    """Drive one async client lifecycle to completion under a hard timeout."""
    return asyncio.run(asyncio.wait_for(coro, TIMEOUT))


@asynccontextmanager
async def connected(params):
    """Spawn the server, initialize, yield (session, InitializeResult).

    Exiting the context (normally, on error, or on cancellation) runs the
    SDK shutdown that reaps the subprocess tree — no orphans.
    """
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            yield session, init


async def call(session, name, args=None):
    """Return (is_error, parsed JSON payload) for one tools/call."""
    res = await session.call_tool(name, args or {})
    texts = [c.text for c in res.content if getattr(c, "type", None) == "text"]
    if texts:
        payload = json.loads(texts[0])
    elif res.structured_content is not None:
        payload = res.structured_content
    else:
        raise AssertionError(f"{name}: tool result carried no JSON content")
    return res.is_error, payload


async def ok(session, name, args=None):
    is_error, payload = await call(session, name, args)
    assert is_error is False, f"{name} unexpectedly isError=True: {payload}"
    return payload


async def err(session, name, args=None):
    is_error, payload = await call(session, name, args)
    assert is_error is True, f"{name} expected isError=True, got: {payload}"
    assert "error" in payload, f"{name} refusal missing error envelope: {payload}"
    return payload["error"]


async def activate(session, root):
    return await ok(session, "activate_repo", {"path": str(root)})


def _validation_errors(payload):
    v = payload.get("validation") or payload.get("error", {}).get("validation") or {}
    return v.get("errors", [])


def _bounds(error_range):
    if isinstance(error_range, dict):
        return error_range["start_byte"], error_range["end_byte"]
    return error_range[0], error_range[1]
