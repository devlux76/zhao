#!/usr/bin/env python
"""Concurrency baseline for issue #199 (Zhao v2 serializes MCP tool calls per repo).

Runs the real MCP server over streamable HTTP in-process (tests/core/concurrency_harness.py).
For each N in --clients a fresh server is started with N concurrent clients on one demo repo.
Total --ops operations are split evenly across the clients and mixed from the
outline/where/uses/inspect reads and, with --write-ratio > 0, replace_body writes on f2
(apply=true, check=true). --check-delay swaps zhao.checks.check_repo for a sleep stub.

  uv run python eval/b5/concurrency.py --clients 1,4,16,64 --ops 800
  .venv/bin/python eval/b5/concurrency.py --write-ratio 0.1 --check-delay 0.5 --ops 200

stale_revision is counted separately from errors. Raw numbers and environment go to --out.
  --selftest    tiny run (N=1,2; 20 ops); asserts sane output. Exit 0 on PASS.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import math
import os
import platform
import random
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.core.concurrency_harness import (  # noqa: E402
    call,
    client,
    demo_registry,
    demo_repo,
    serve_http,
    slow_check,
)
from zhao import checks  # noqa: E402


def _pct(sorted_ms: list[float], p: float) -> float:
    """Nearest-rank percentile of an ascending list (0.0 when empty)."""
    if not sorted_ms:
        return 0.0
    rank = max(1, math.ceil(p / 100 * len(sorted_ms)))
    return sorted_ms[rank - 1]


READ_TOOLS = ("outline", "where", "uses", "inspect")


def _split(total: int, n: int) -> list[int]:
    """Split total ops across n clients as evenly as possible."""
    base, extra = divmod(total, n)
    return [base + (1 if i < extra else 0) for i in range(n)]


def _pick(rng: random.Random, files: int, write_ratio: float) -> tuple[str, dict[str, Any]]:
    """Choose the next operation: a replace_body write on f2, or a read over one demo file."""
    path = f"m{rng.randrange(files)}.demo"
    if write_ratio > 0 and rng.random() < write_ratio:
        code = f"return {rng.randrange(10**6)}"
        return "replace_body", {"path": path, "name_path": "f2", "code": code, "apply": True, "check": True}
    tool = rng.choice(READ_TOOLS)
    if tool == "outline":
        return tool, {"path": path}
    if tool == "where":
        return tool, {"name": "f0"}
    if tool == "uses":
        return tool, {"name_path": "f0"}
    return tool, {"path": path, "name_path": "f1"}


def _classify(is_error: bool, body: Any) -> str:
    """Map one tool result to ok, stale_revision or error."""
    code = None
    if isinstance(body, dict):
        code = body.get("error_code")
        err = body.get("error")
        if code is None and isinstance(err, dict):
            code = err.get("code")  # write tools nest the code: {"error": {"code": ...}}
    if code == "stale_revision":
        return "stale_revision"
    if is_error or code:
        return "error"
    return "ok"


async def _run_n(url: str, root: Path, n: int, ops: int, files: int, write_ratio: float) -> dict[str, Any]:
    """Drive ops operations through n concurrent clients; return per-op samples and wall time."""
    plans = _split(ops, n)
    samples: list[tuple[str, float, str]] = []

    async def worker(idx: int, sess: Any) -> None:
        rng = random.Random(idx)
        for _ in range(plans[idx]):
            tool, args = _pick(rng, files, write_ratio)
            started = time.perf_counter()
            try:
                is_error, body = await call(sess, tool, **args)
                outcome = _classify(is_error, body)
            except Exception:  # transport or protocol failure counts as an error
                outcome = "error"
            samples.append((tool, (time.perf_counter() - started) * 1000, outcome))

    async with contextlib.AsyncExitStack() as stack:
        sessions = [await stack.enter_async_context(client(url, root)) for _ in range(n)]
        started = time.perf_counter()
        await asyncio.gather(*(worker(i, s) for i, s in enumerate(sessions)))
        wall = time.perf_counter() - started
    return {"samples": samples, "wall_s": wall}


def _summarize(n: int, raw: dict[str, Any]) -> dict[str, Any]:
    """Aggregate one N-client run into throughput, latency percentiles and outcome counts."""
    samples, wall = raw["samples"], raw["wall_s"]
    lat = sorted(ms for _, ms, _ in samples)
    outcomes = Counter(outcome for _, _, outcome in samples)
    return {
        "clients": n,
        "ops": len(samples),
        "wall_s": round(wall, 3),
        "ops_per_s": round(len(samples) / wall, 1) if wall > 0 else 0.0,
        "p50_ms": round(_pct(lat, 50), 2),
        "p95_ms": round(_pct(lat, 95), 2),
        "p99_ms": round(_pct(lat, 99), 2),
        "mean_ms": round(sum(lat) / len(lat), 2) if lat else 0.0,
        "ok": outcomes["ok"],
        "errors": outcomes["error"],
        "stale_revision": outcomes["stale_revision"],
        "by_tool": dict(Counter(tool for tool, _, _ in samples)),
    }


def _bench(clients: list[int], ops: int, files: int, write_ratio: float, check_delay: float) -> list[dict[str, Any]]:
    """For each N, start a fresh server and fresh demo repo, then measure N concurrent clients."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="zhao-b5-conc-") as tmp:
        for n in clients:
            run_dir = Path(tmp) / f"n{n}"
            root = demo_repo(run_dir, n_files=files)
            os.environ["ZHAO_STATE_DIR"] = str(run_dir / "state")
            patch = mock.patch.object(checks, "check_repo", slow_check(check_delay)) if check_delay > 0 else contextlib.nullcontext()
            with patch, serve_http(demo_registry()) as url:
                raw = asyncio.run(_run_n(url, root, n, ops, files, write_ratio))
            results.append(_summarize(n, raw))
    return results


def _git_commit() -> str:
    """Short HEAD hash, with a -dirty suffix when tracked files have uncommitted changes."""
    try:
        head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{head}-dirty" if dirty else head


def _environment() -> dict[str, Any]:
    """Machine and code identity recorded alongside the numbers."""
    return {
        "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "git_commit": _git_commit(),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def _markdown(results: list[dict[str, Any]]) -> str:
    """Render per-N results as a markdown table."""
    lines = [
        "| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        lines.append(
            f"| {r['clients']} | {r['ops']} | {r['wall_s']} | {r['ops_per_s']} | {r['p50_ms']} "
            f"| {r['p95_ms']} | {r['p99_ms']} | {r['errors']} | {r['stale_revision']} |"
        )
    return "\n".join(lines)


def _emit(results: list[dict[str, Any]], config: dict[str, Any], out: Path) -> None:
    """Print the markdown table and write raw results plus environment as JSON."""
    payload = {"config": config, "environment": _environment(), "results": results}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(_markdown(results))
    print(f"\nwrote {out}")


def _selftest() -> int:
    """Tiny run (N=1,2; 20 ops, a few writes); assert sane output. Returns the exit code."""
    cfg = {"clients": [1, 2], "ops": 20, "files": 4, "write_ratio": 0.2, "check_delay": 0.01}
    with tempfile.TemporaryDirectory(prefix="zhao-b5-selftest-") as tmp:
        out = Path(tmp) / "selftest.json"
        results = _bench(**cfg)
        _emit(results, cfg, out)
        saved = json.loads(out.read_text(encoding="utf-8"))
    problems: list[str] = []
    if [r["clients"] for r in results] != [1, 2]:
        problems.append("unexpected clients list")
    if len(saved["results"]) != 2 or "git_commit" not in saved["environment"]:
        problems.append("JSON output incomplete")
    for r in results:
        n = r["clients"]
        if r["ops"] != 20:
            problems.append(f"N={n}: ops {r['ops']} != 20")
        if r["ok"] + r["errors"] + r["stale_revision"] != r["ops"]:
            problems.append(f"N={n}: outcome counts do not add up")
        if r["errors"]:
            problems.append(f"N={n}: {r['errors']} unexpected errors")
        if not (r["ops_per_s"] > 0 and 0 < r["p50_ms"] <= r["p95_ms"] <= r["p99_ms"]):
            problems.append(f"N={n}: implausible throughput or latency")
    if problems:
        print("FAIL: " + "; ".join(problems))
        return 1
    print("PASS")
    return 0


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Concurrent MCP HTTP throughput and latency baseline (#199).")
    p.add_argument("--clients", default="1,4,16,64", help="comma-separated client counts N")
    p.add_argument("--ops", type=int, default=400, help="total operations per N, split across clients")
    p.add_argument("--files", type=int, default=64, help="demo repo size (m{i}.demo files)")
    p.add_argument("--write-ratio", type=float, default=0.0, help="fraction of ops that are replace_body writes")
    p.add_argument("--check-delay", type=float, default=0.0, help="seconds each check=true write spends in a stub check_repo (0 keeps the real check)")
    p.add_argument("--out", type=Path, default=ROOT / "eval/b5/concurrency-results.json", help="JSON output path")
    p.add_argument("--selftest", action="store_true", help="tiny sanity run; exit 0 on PASS")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for name in ("", "httpx", "mcp", "uvicorn", "zhao"):
        logging.getLogger(name).setLevel(logging.WARNING)
    args = _parse(argv)
    if args.selftest:
        return _selftest()
    clients = [int(x) for x in args.clients.split(",") if x.strip()]
    cfg = {"clients": clients, "ops": args.ops, "files": args.files, "write_ratio": args.write_ratio, "check_delay": args.check_delay}
    results = _bench(**cfg)
    _emit(results, cfg, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
