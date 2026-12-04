"""Acceptance tests for same-repo read concurrency over HTTP (#199, phase 5).

Tests marked xfail(strict=True) describe behaviour that the phase-5 fix has not
implemented yet; the marker must be removed once the fix lands.
"""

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
)
from zhao import nav


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_STATE_DIR", str(tmp_path / "state"))


@pytest.mark.xfail(strict=True, reason="#199 phase 5: same-repo read tools overlap instead of queueing behind the repo lock")
def test_same_repo_reads_overlap(tmp_path, monkeypatch):
    root = demo_repo(tmp_path, n_files=8)
    rec = IntervalRecorder()
    for attr in ("outline", "where", "inspect"):
        rec.wrap(monkeypatch, nav, attr, label=attr, delay=0.2)

    async def one(url: str, i: int, barrier: asyncio.Barrier, marks: list[float]) -> tuple[bool, object, float]:
        async with client(url, root) as sess:
            await barrier.wait()  # every session is open before any timed call starts
            marks.append(time.perf_counter())
            if i % 3 == 0:
                out = await call(sess, "outline", path=f"m{i % 8}.demo")
            elif i % 3 == 1:
                out = await call(sess, "where", name="f0")
            else:
                out = await call(sess, "inspect", path=f"m{i % 8}.demo", name_path="f1")
            return (*out, time.perf_counter())

    async def all_clients(url: str, marks: list[float]) -> list[tuple[bool, object, float]]:
        barrier = asyncio.Barrier(16)
        return list(await asyncio.gather(*(one(url, i, barrier, marks) for i in range(16))))

    marks: list[float] = []
    with serve_http(demo_registry()) as url:
        results = asyncio.run(all_clients(url, marks))
    elapsed = max(end for *_, end in results) - min(marks)
    assert rec.max_concurrency() >= 8, rec.max_concurrency()
    assert elapsed < 3 * 0.2 + 1.0, elapsed
    assert all(not err for err, *_ in results), results


def test_reads_overlap_across_tools_and_clients_all_succeed(tmp_path):
    root = demo_repo(tmp_path, n_files=8)
    reads = [
        ("outline", {"path": "m0.demo"}),
        ("where", {"name": "f0"}),
        ("uses", {"name_path": "f0"}),
        ("search", {"query": "f0"}),
    ]

    async def run_reads(sess, shift: int) -> dict[str, tuple[bool, object]]:
        order = reads[shift:] + reads[:shift]
        return {tool: await call(sess, tool, **args) for tool, args in order}

    async def one_client(url: str, shift: int) -> dict[str, tuple[bool, object]]:
        async with client(url, root) as sess:
            return await run_reads(sess, shift)

    async def scenario(url: str):
        async with client(url, root) as sess:
            baseline = await run_reads(sess, 0)
        results = await asyncio.gather(*(one_client(url, i % len(reads)) for i in range(16)))
        return baseline, results

    with serve_http(demo_registry()) as url:
        baseline, results = asyncio.run(scenario(url))
    assert all(not err for err, _ in baseline.values()), baseline
    for per_client in results:
        for tool, _ in reads:
            err, body = per_client[tool]
            assert not err, (tool, body)
            assert body == baseline[tool][1], tool


@pytest.mark.xfail(strict=True, reason="#199 phase 5: ZHAO_READ_CONCURRENCY caps same-repo read concurrency")
def test_read_concurrency_limit_honoured(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHAO_READ_CONCURRENCY", "4")
    root = demo_repo(tmp_path, n_files=8)
    rec = IntervalRecorder()
    rec.wrap(monkeypatch, nav, "outline", label="outline", delay=0.1)

    async def one(url: str, i: int) -> list[tuple[bool, object]]:
        async with client(url, root) as sess:
            return list(await asyncio.gather(
                *(call(sess, "outline", path=f"m{(i + j) % 8}.demo") for j in range(4))
            ))

    async def all_clients(url: str) -> list[list[tuple[bool, object]]]:
        return list(await asyncio.gather(*(one(url, i) for i in range(8))))

    with serve_http(demo_registry()) as url:
        per_client = asyncio.run(all_clients(url))
    results = [r for batch in per_client for r in batch]
    assert len(results) == 32
    assert rec.max_concurrency("outline") == 4, rec.max_concurrency("outline")
    assert all(not err for err, _ in results), results
