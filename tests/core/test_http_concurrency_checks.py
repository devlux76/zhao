"""Acceptance tests for #199: slow container checks must not serialize other MCP work.

Spec: docs/specs/http-concurrency.md section 6. A slow check=true write runs outside
the reader and writer paths, so it does not block reads or unrelated writes.
"""

from __future__ import annotations

import asyncio
import time

from tests.core.concurrency_harness import (
    IntervalRecorder,
    call,
    client,
    demo_registry,
    demo_repo,
    serve_http,
    slow_check,
)
from zhao import checks


def test_slow_check_does_not_block_reads(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path)
    monkeypatch.setattr(checks, "check_repo", slow_check(2.0))

    async def scenario(url: str):
        async with client(url, root) as sa, client(url, root) as sb:
            task_a = asyncio.create_task(
                call(sa, "replace_body", path="m0.demo", name_path="f2", code="return 7", check=True, apply=True)
            )
            await asyncio.sleep(0.3)
            started_b = time.perf_counter()
            is_error_b, body_b = await call(sb, "outline", path="m1.demo")
            latency_b = time.perf_counter() - started_b
            is_error_a, body_a = await task_a
            return latency_b, (is_error_a, body_a), (is_error_b, body_b)

    with serve_http(demo_registry()) as url:
        latency_b, (is_error_a, body_a), (is_error_b, body_b) = asyncio.run(scenario(url))
    assert not is_error_b, body_b
    assert latency_b < 0.5, f"read blocked behind check for {latency_b:.2f}s"
    assert not is_error_a, body_a
    assert body_a["applied"] is True
    assert "return 7" in (root / "m0.demo").read_text(encoding="utf-8")


def test_slow_check_does_not_block_unrelated_write(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path)
    monkeypatch.setattr(checks, "check_repo", slow_check(2.0))

    async def timed(sess, **args):
        result = await call(sess, "replace_body", **args)
        return result, time.perf_counter()

    async def scenario(url: str):
        async with client(url, root) as sa, client(url, root) as sb:
            task_a = asyncio.create_task(
                timed(sa, path="m0.demo", name_path="f2", code="return 7", check=True, apply=True)
            )
            await asyncio.sleep(0.3)
            res_b, done_b = await timed(sb, path="m1.demo", name_path="f2", code="return 8", apply=True)
            res_a, done_a = await task_a
            return (res_a, done_a), (res_b, done_b)

    with serve_http(demo_registry()) as url:
        (res_a, done_a), (res_b, done_b) = asyncio.run(scenario(url))
    assert not res_b[0], res_b[1]
    assert not res_a[0], res_a[1]
    assert done_b < done_a, "unrelated write waited for the container check"
    assert "return 7" in (root / "m0.demo").read_text(encoding="utf-8")
    assert "return 8" in (root / "m1.demo").read_text(encoding="utf-8")


def _two_check_writes(tmp_path, monkeypatch) -> IntervalRecorder:
    """Two check=true writes to different files, each container check sleeping 0.5 s; returns the recorder."""
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path)
    monkeypatch.setattr(checks, "check_repo", slow_check(0.5))
    rec = IntervalRecorder()
    rec.wrap(monkeypatch, checks, "check_repo", label="check")

    async def one(url: str, path: str):
        async with client(url, root) as sess:
            return await call(sess, "replace_body", path=path, name_path="f2", code="return 7", check=True, apply=True)

    async def scenario(url: str):
        return await asyncio.gather(one(url, "m0.demo"), one(url, "m1.demo"))

    with serve_http(demo_registry()) as url:
        results = asyncio.run(scenario(url))
    assert all(not err for err, _ in results), results
    return rec


def test_check_limit_one_serializes_container_checks(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_CHECK_CONCURRENCY", "1")
    rec = _two_check_writes(tmp_path, monkeypatch)
    assert rec.max_concurrency("check") == 1


def test_default_check_limit_lets_two_checks_overlap(tmp_path, monkeypatch):
    monkeypatch.delenv("ZHAO_CHECK_CONCURRENCY", raising=False)
    rec = _two_check_writes(tmp_path, monkeypatch)
    assert rec.max_concurrency("check") == 2


def test_failing_check_refuses_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path)
    target = root / "m0.demo"
    before = target.read_bytes()
    monkeypatch.setattr(checks, "check_repo", slow_check(0.2, ok=False))

    async def go(url: str):
        async with client(url, root) as sess:
            return await call(
                sess, "replace_body", path="m0.demo", name_path="f2", code="return 7", check=True, apply=True
            )

    with serve_http(demo_registry()) as url:
        is_error, body = asyncio.run(go(url))
    assert is_error, body
    assert body["error"]["code"] == "check_failed"
    assert target.read_bytes() == before


def test_check_runs_on_overlay_not_disk_before_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))
    root = demo_repo(tmp_path)
    target = root / "m0.demo"
    original = target.read_bytes()
    seen: dict = {}

    def recording_check(*args, **kwargs):
        seen["disk"] = target.read_bytes()
        seen["kwargs"] = kwargs
        return checks.CheckResult(ok=True)

    monkeypatch.setattr(checks, "check_repo", recording_check)

    async def go(url: str):
        async with client(url, root) as sess:
            return await call(
                sess, "replace_body", path="m0.demo", name_path="f2", code="return 7", check=True, apply=True
            )

    with serve_http(demo_registry()) as url:
        is_error, body = asyncio.run(go(url))
    assert not is_error, body
    assert seen, "check_repo was never called"
    assert seen["disk"] == original, "check ran after the write"
    assert b"return 7" in seen["kwargs"]["overlay"]["m0.demo"]
    assert b"return 7" in target.read_bytes()
