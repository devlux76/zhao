"""Shared helpers for the M3.4 streamable-HTTP + surface-extension suite
(docs/specs/m3-tests.md §4; m3.md §3.4).

Drives the REAL server over streamable-HTTP with the official mcp SDK client.
Probed against the INSTALLED mcp 2.3.0 (not guessed): the client factory is
``from mcp.client.streamable_http import streamable_http_client`` (underscored;
the older ``streamablehttp_client`` name does not exist here), it yields a
2-tuple (read_stream, write_stream), and the server endpoint is the SDK default
``/mcp`` (``MCPServer.run_streamable_http_async(host, port, streamable_http_path
='/mcp')``). No glyphon.mcp_server import, so the suite stays collectable while
the HTTP entry is absent (red-first).

Hermetic: every server subprocess gets GLYPHON_STATE_DIR pointed at a fresh
pytest tmp dir; loopback (127.0.0.1) only; a free port per server via a bind-0
probe; the subprocess is ALWAYS reaped (terminate -> wait -> kill on timeout) in
a finally block, and each client lifecycle runs inside one asyncio.run under
asyncio.wait_for (no hangs).

Isolation choice (flagged in the tester report): a FRESH server per transport
per case. apply/undo mutate disk + graph; refusals and no_active_repo need clean
state; a shared server would be order-dependent and non-deterministic.

Parity fixture equivalence (flagged): two equivalent fresh fixtures (identical
bytes, distinct tmp roots + state dirs) per case, one per transport. Two volatile
fields are normalized before the byte comparison: the absolute repo root path
and the random uuid4 ``batch_id``. These differ across ANY two fresh fixtures
(even two stdio servers), so the parity gate compares the transport-produced
payload modulo exactly those inherently non-deterministic values; everything
else (key order, spacing, revisions, diffs, sites) must match byte-for-byte.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from m1.conftest import _write_proj
from m2.mcp_util import (  # noqa: F401 (reused transport-agnostic helpers)
    TIMEOUT, activate, call, connected, err, ok, run,
)

# The 12 frozen stdio tools + the 5 M3.4 additions (m3.md §3.4).
EXPECTED_TOOLS_17 = {
    "activate_repo", "status", "outline", "inspect", "where", "uses",
    "impact", "search", "diagnostics", "replace_body", "undo", "reindex",
    "insert_adjacent", "delete", "text_edit", "apply_batch", "rename",
}

_PORT_WAIT = 15  # seconds; a server that never binds is a clean failure
_BATCH_RE = re.compile(r'"batch_id": "[0-9a-f]{32}"')


def free_port() -> int:
    """Bind port 0 on loopback, return the OS-assigned free port, close.

    Deterministic free-port probe (no fixed-port collisions). The tiny TOCTOU
    window before the server rebinds is acceptable in a hermetic single-test
    process; if the port is stolen the port-wait times out cleanly.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def mk_repo(root: Path, sources: dict) -> Path:
    """Write a hermetic corpus + git-init (the m2 git ls-files walk branch)."""
    _write_proj(root, sources)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    return root


def stdio_params(root: Path, state: Path, cwd: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable, args=["-m", "glyphon.mcp_server"],
        env={"GLYPHON_STATE_DIR": str(state)}, cwd=str(cwd),
    )


def _http_env(state: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("GLYPHON_HTTP_HOST", "GLYPHON_HTTP_PORT")}
    env["GLYPHON_STATE_DIR"] = str(state)
    return env


def _wait_port(port: int, proc: subprocess.Popen) -> None:
    deadline = time.time() + _PORT_WAIT
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = proc.stderr.read().decode("utf-8", "replace")[-1500:]
            raise AssertionError(f"HTTP server exited early (rc={proc.returncode}):\n{tail}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"HTTP server never bound 127.0.0.1:{port} within {_PORT_WAIT}s")


@contextmanager
def http_server(root: Path, state: Path, cwd: Path):
    """Spawn ``python -m glyphon.mcp_server --http`` on a free loopback port.

    Yields SimpleNamespace(url, port, proc). ALWAYS reaps the subprocess on exit
    (normal, error, or cancellation): terminate -> wait -> kill. No orphans.
    """
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "glyphon.mcp_server",
         "--http", "--host", "127.0.0.1", "--port", str(port)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_http_env(state), cwd=str(cwd),
    )
    try:
        _wait_port(port, proc)
        yield SimpleNamespace(url=f"http://127.0.0.1:{port}/mcp", port=port, proc=proc)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@asynccontextmanager
async def connected_http(url: str):
    """Connect the SDK streamable-HTTP client, initialize, yield (session, init).

    Context exit runs the SDK shutdown (DELETE session terminate). The server
    PROCESS is reaped separately by http_server.
    """
    async with streamable_http_client(url) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            yield session, init


@asynccontextmanager
async def http_session(root: Path, state: Path, cwd: Path):
    """Spawn + connect + initialize in one async context; yield the session.

    Exiting reaps the subprocess (http_server) and closes the client session.
    """
    with http_server(root, state, cwd) as hs:
        async with connected_http(hs.url) as (session, init):
            yield session


async def raw(session, name: str, args=None):
    """Return (is_error, FIRST TextContent.text verbatim) for one tools/call.

    Unlike m2.mcp_util.call this does NOT json-parse: parity compares the raw
    wire bytes. A refusal / unknown-tool text is captured as-is.
    """
    res = await session.call_tool(name, args or {})
    texts = [c.text for c in res.content if getattr(c, "type", None) == "text"]
    if not texts:
        raise AssertionError(f"{name}: tool result carried no text content")
    return res.is_error, texts[0]


def norm(text: str, root: Path) -> str:
    """Normalize the two inherently volatile fields for the parity comparison."""
    text = text.replace(str(root), "<ROOT>")
    return _BATCH_RE.sub('"batch_id": "<BATCH>"', text)


def parity_check(tmp_path: Path, sources: dict, requests: list, label: str = "proj"):
    """Drive the SAME request sequence over stdio and HTTP on equivalent fresh
    fixtures; assert byte-identical payloads (mod root + batch_id) + isError.

    Each leg activates its own repo first (the activate path arg necessarily
    differs per fixture, so it is not part of the compared identical requests).
    """
    root_s = mk_repo(tmp_path / f"{label}_stdio", sources)
    root_h = mk_repo(tmp_path / f"{label}_http", sources)
    state_s = tmp_path / f"{label}_stdio_state"
    state_h = tmp_path / f"{label}_http_state"
    params_s = stdio_params(root_s, state_s, tmp_path)

    async def body():
        async with connected(params_s) as (s_sess, _):
            await activate(s_sess, root_s)
            s_res = [await raw(s_sess, n, a) for n, a in requests]
        with http_server(root_h, state_h, tmp_path) as hs:
            async with connected_http(hs.url) as (h_sess, _):
                await activate(h_sess, root_h)
                h_res = [await raw(h_sess, n, a) for n, a in requests]
        assert len(s_res) == len(h_res)
        for (n, a), (se, st), (he, ht) in zip(requests, s_res, h_res):
            assert se == he, f"{label}/{n}: isError differs stdio={se} http={he}"
            assert norm(st, root_s) == norm(ht, root_h), (
                f"{label}/{n} args={a}: payload differs\nstdio: {st}\nhttp:  {ht}"
            )

    run(body())
