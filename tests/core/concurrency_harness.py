"""Reusable in-process HTTP concurrency harness for the Zhao v2 MCP server.

The real ``zhao.mcp_server.server`` is served over streamable HTTP inside the pytest
process (so monkeypatches apply) on a daemon thread with its own event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.core.test_tx_and_checks import TxDemoPack
from zhao import checks, limits, mcp_server, mcp_session, plugins
from zhao.plugins import PackRegistry


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def demo_repo(tmp_path: Path, n_files: int = 4) -> Path:
    """Repo of ``m{i}.demo`` files, each with f0..f2 where f1 calls f0."""
    root = tmp_path / "demo"
    root.mkdir(parents=True, exist_ok=True)
    body = "def f0():\n    return 0\n\ndef f1():\n    return f0()\n\ndef f2():\n    return 2\n"
    for i in range(n_files):
        (root / f"m{i}.demo").write_text(body, encoding="utf-8")
    return root


def demo_registry() -> PackRegistry:
    """Registry holding only the synthetic ``.demo`` pack (TxDemoPack)."""
    return PackRegistry(packs={"txdemo": TxDemoPack()})


def _wait_for_port(port: int, thread: threading.Thread, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not thread.is_alive():
            raise RuntimeError("zhao HTTP harness server thread exited before listening")
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.2):
            return
        time.sleep(0.02)
    raise TimeoutError(f"zhao HTTP harness did not listen on 127.0.0.1:{port}")


@contextlib.contextmanager
def serve_http(registry: PackRegistry) -> Iterator[str]:
    """Serve the real MCP server over streamable HTTP in a daemon thread; yield its /mcp URL."""
    plugins.reset_registry(registry)
    limits.reset()
    mcp_session.set_transport_mode(http=True)
    port = free_port()
    app = mcp_server.server.streamable_http_app(host="127.0.0.1")
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=lambda: asyncio.run(uv.serve()), name="zhao-http-harness", daemon=True)
    thread.start()
    try:
        _wait_for_port(port, thread)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        uv.should_exit = True
        thread.join(timeout=10)
        for key in list(mcp_session._shared):
            mcp_session._shared[key].refs = 1
            mcp_session._release(key)
        limits.reset()
        mcp_session._GLOBAL_STATE.clear()
        mcp_session.set_transport_mode(http=False)
        plugins.reset_registry(None)


class IntervalRecorder:
    """Thread-safe record of (label, start, end, thread id) for wrapped callables."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: list[tuple[str, float, float, int]] = []

    def wrap(
        self, monkeypatch: pytest.MonkeyPatch, module: Any, attr: str,
        label: str | None = None, delay: float = 0.0,
    ) -> None:
        """Replace ``module.attr``; each call is recorded, with ``delay`` sleeping inside the interval."""
        original = getattr(module, attr)
        name = label or attr

        @functools.wraps(original)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()
            try:
                if delay:
                    time.sleep(delay)
                return original(*args, **kwargs)
            finally:
                end = time.perf_counter()
                with self._lock:
                    self._rows.append((name, start, end, threading.get_ident()))

        monkeypatch.setattr(module, attr, wrapper)

    def intervals(self, label: str | None = None) -> list[tuple[str, float, float, int]]:
        with self._lock:
            return [row for row in self._rows if label is None or row[0] == label]

    def max_concurrency(self, label: str | None = None) -> int:
        """Maximum number of simultaneously open intervals (touching intervals do not overlap)."""
        events: list[tuple[float, int]] = []
        for _, start, end, _ in self.intervals(label):
            events.append((start, 1))
            events.append((end, -1))
        events.sort()  # at equal times the close (-1) sorts before the open (+1)
        best = current = 0
        for _, delta in events:
            current += delta
            best = max(best, current)
        return best


def slow_check(delay: float, ok: bool = True) -> Callable[..., checks.CheckResult]:
    """Stub for ``zhao.checks.check_repo`` that sleeps ``delay`` seconds then returns ``CheckResult(ok=ok)``."""

    def stub(*args: Any, **kwargs: Any) -> checks.CheckResult:
        time.sleep(delay)
        return checks.CheckResult(ok=ok)

    return stub


def _wire(res: Any) -> tuple[bool, Any]:
    return bool(res.is_error), json.loads(res.content[0].text)


@contextlib.asynccontextmanager
async def client(url: str, root: Path) -> AsyncIterator[ClientSession]:
    """Open a streamable-HTTP MCP session, initialize it and activate ``root``."""
    async with streamable_http_client(url) as (r, w, *_), ClientSession(r, w) as sess:
        await sess.initialize()
        is_error, body = _wire(await sess.call_tool("activate_repo", {"path": str(root)}))
        assert not is_error, body
        yield sess


async def call(sess: ClientSession, tool: str, **args: Any) -> tuple[bool, Any]:
    """Call a tool; return (is_error, parsed JSON body)."""
    return _wire(await sess.call_tool(tool, args))
