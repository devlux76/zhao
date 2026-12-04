"""Smoke tests for the in-process HTTP concurrency harness (tests/core/concurrency_harness.py)."""

from __future__ import annotations

import asyncio
import time

import pytest

from tests.core.concurrency_harness import (
    IntervalRecorder,
    call,
    client,
    demo_registry,
    demo_repo,
    serve_http,
    slow_check,
)
from zhao import checks, nav


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))


def test_two_clients_outline_concurrently(tmp_path, monkeypatch):
    root = demo_repo(tmp_path)
    rec = IntervalRecorder()
    rec.wrap(monkeypatch, nav, "outline", label="outline", delay=0.05)

    async def one(url: str) -> tuple[bool, object]:
        async with client(url, root) as sess:
            return await call(sess, "outline", path="m0.demo")

    async def both(url: str) -> list[tuple[bool, object]]:
        return list(await asyncio.gather(one(url), one(url)))

    with serve_http(demo_registry()) as url:
        results = asyncio.run(both(url))
    assert len(rec.intervals("outline")) == 2
    # Same-repo tool calls are serialized by the repo lock: never more than one in flight.
    assert rec.max_concurrency("outline") == 1
    assert all(not err for err, _ in results), results


def test_write_through_harness_applies(tmp_path):
    root = demo_repo(tmp_path)
    target = root / "m0.demo"
    before = target.read_text(encoding="utf-8")

    async def go(url: str) -> tuple[bool, object]:
        async with client(url, root) as sess:
            return await call(
                sess, "replace_body", path="m0.demo", name_path="f0", code="return 42", apply=True
            )

    with serve_http(demo_registry()) as url:
        is_error, body = asyncio.run(go(url))
    assert not is_error, body
    assert body["applied"] is True
    after = target.read_text(encoding="utf-8")
    assert after != before and "return 42" in after


def test_slow_check_stub_is_honoured(tmp_path, monkeypatch):
    root = demo_repo(tmp_path)
    delay = 0.3
    monkeypatch.setattr(checks, "check_repo", slow_check(delay))

    async def go(url: str) -> tuple[bool, object]:
        async with client(url, root) as sess:
            return await call(
                sess, "replace_body", path="m0.demo", name_path="f0", code="return 5",
                check=True, apply=False,
            )

    with serve_http(demo_registry()) as url:
        started = time.perf_counter()
        is_error, body = asyncio.run(go(url))
        elapsed = time.perf_counter() - started
    assert not is_error, body
    assert elapsed >= delay
