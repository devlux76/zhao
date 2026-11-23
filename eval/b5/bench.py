#!/usr/bin/env python
"""B5 index-performance harness — docs/specs/m1.3.md §2, docs/evaluation.md B5.

Measures, on tmp dirs, SINGLE CORE (process pinned to one CPU via
sched_setaffinity + Ladybug `CALL threads=1`; no harness parallelism):

  cold          index_repo from an empty store      -> files/s/core (>=500)
  incremental   single-file update + reindex        -> ms          (<50)
  queries       where/uses/impact p50/p95 over >=100 queries per API
                on the 10k repo                     -> p95         (<100 ms)

Phases can run in separate commands against a shared --workdir (the 10k cold
index may exceed a single shell timeout):

  uv run python eval/b5/bench.py --size 1k
  uv run python eval/b5/bench.py --size 10k --phase gen,cold --workdir DIR
  uv run python eval/b5/bench.py --size 10k --phase incremental,queries --workdir DIR

  --selftest    tiny repo; asserts the harness itself runs and reports sane
                numbers (the harness's own acceptance test). Exit 0 on PASS.

Results accumulate in <workdir>/results.json (raw numbers + environment).
"""

import argparse
import hashlib
import importlib.metadata as md
import json
import math
import os
import platform
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen_repo import SIZES, expected_counts, generate  # noqa: E402

from glyphon.graph import init_schema, open_graph  # noqa: E402
from glyphon.indexer import index_repo  # noqa: E402
from glyphon.read import Repo, impact, uses, where  # noqa: E402

DEFAULT_SEED = 20261123
QUERIES_PER_API = 120  # >=100 per API on the 10k repo (spec §2)
IMPACT_DEPTH = 3
INCREMENTAL_UPDATES = 5


def _pin_single_core() -> dict:
    info = {"affinity_pinned": False, "ladybug_threads": None}
    try:
        allowed = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(0, {allowed[0]})
        info["affinity_pinned"] = True
        info["pinned_cpu"] = allowed[0]
    except (AttributeError, OSError):
        pass
    return info


def _environment() -> dict:
    cpu = "unknown"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    versions = {}
    for pkg in ("ladybug", "tree-sitter", "tree-sitter-python", "tree-sitter-typescript"):
        try:
            versions[pkg] = md.version(pkg)
        except md.PackageNotFoundError:
            versions[pkg] = "unknown"
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu": cpu,
        "cpu_count": os.cpu_count(),
        "versions": versions,
    }


def _open(repo: Path, store: Path, single_core: bool):
    g = open_graph(store)
    init_schema(g)
    if single_core:
        g.conn.execute("CALL threads=1")
    g.root = repo
    return g


def _percentile(sorted_vals: list[float], q: float) -> float:
    """Nearest-rank percentile."""
    if not sorted_vals:
        return float("nan")
    idx = max(0, math.ceil(q * len(sorted_vals)) - 1)
    return sorted_vals[min(idx, len(sorted_vals) - 1)]


def phase_gen(workdir: Path, n: int, seed: int) -> dict:
    repo = workdir / "repo"
    t0 = time.perf_counter()
    meta = generate(repo, n, seed)
    return {"gen_seconds": time.perf_counter() - t0, **meta}


def phase_cold(workdir: Path, n: int, single_core: bool, progress_every: int = 500) -> dict:
    repo = workdir / "repo"
    g = _open(repo, workdir / "store-cold", single_core)
    # Measurement-only progress instrumentation: count committed per-file
    # writes so long (10k) runs are observable; restored afterwards.
    import glyphon.indexer as indexer_mod

    orig_replace = indexer_mod.replace_file
    state = {"done": 0, "t0": time.perf_counter()}

    def counting_replace(*a, **k):
        r = orig_replace(*a, **k)
        state["done"] += 1
        if progress_every and state["done"] % progress_every == 0:
            el = time.perf_counter() - state["t0"]
            print(
                f"  cold progress: {state['done']}/{n} files in {el:.1f}s "
                f"({state['done'] / el:.1f} files/s so far)",
                flush=True,
            )
        return r

    indexer_mod.replace_file = counting_replace
    t0 = time.perf_counter()
    try:
        report = index_repo(repo, g)
    finally:
        indexer_mod.replace_file = orig_replace
    seconds = time.perf_counter() - t0
    exp = expected_counts(n)
    return {
        "cold_seconds": seconds,
        "cold_files_per_s": n / seconds if seconds > 0 else float("inf"),
        "report": {
            "indexed": report.indexed,
            "skipped": report.skipped,
            "removed": report.removed,
            "symbols": report.symbols,
            "refs": report.refs,
            "unresolved": report.unresolved,
        },
        "expected": exp,
        "counts_match": (
            report.indexed == exp["files"]
            and report.symbols == exp["symbols"]
            and report.refs == exp["refs"]
        ),
    }


def phase_incremental(workdir: Path, n: int, single_core: bool) -> dict:
    repo = workdir / "repo"
    g = _open(repo, workdir / "store-cold", single_core)
    target = repo / f"pkg_{(n // 2) // 100:03d}" / f"mod_{n // 2:05d}.py"
    base = target.read_bytes()
    timings = []
    reports = []
    try:
        for i in range(INCREMENTAL_UPDATES):
            # one realistic single-file edit: append a new function that
            # calls an existing one (new symbol + new resolved ref)
            target.write_bytes(
                base + f"\ndef extra_{i}(x):\n    return fn_{n // 2}_0(x) + {i}\n".encode()
            )
            t0 = time.perf_counter()
            report = index_repo(repo, g)
            timings.append((time.perf_counter() - t0) * 1000.0)
            reports.append({"indexed": report.indexed, "skipped": report.skipped})
    finally:
        target.write_bytes(base)
        index_repo(repo, g)  # restore the stored state to the pristine bytes
    return {
        "incremental_ms": timings,
        "incremental_ms_median": statistics.median(timings),
        "incremental_ms_max": max(timings),
        "single_file_updates": all(r["indexed"] == 1 for r in reports),
        "updates": reports,
    }


def phase_queries(workdir: Path, n: int, seed: int, per_api: int, single_core: bool) -> dict:
    repo = workdir / "repo"
    g = _open(repo, workdir / "store-cold", single_core)
    repo_obj = Repo(graph=g, root=repo)
    rng = random.Random(seed + 1)
    names = [f"fn_{rng.randrange(n)}_{rng.randrange(10)}" for _ in range(per_api)]
    out: dict = {"queries_per_api": per_api, "impact_depth": IMPACT_DEPTH}
    for api, fn in (
        ("where", lambda nm: where(repo_obj, nm)),
        ("uses", lambda nm: uses(repo_obj, nm)),
        ("impact", lambda nm: impact(repo_obj, nm, IMPACT_DEPTH)),
    ):
        timings = []
        empty = 0
        for nm in names:
            t0 = time.perf_counter()
            res = fn(nm)
            timings.append((time.perf_counter() - t0) * 1000.0)
            if not res:
                empty += 1
        s = sorted(timings)
        out[api] = {
            "n": len(timings),
            "p50_ms": _percentile(s, 0.50),
            "p95_ms": _percentile(s, 0.95),
            "max_ms": s[-1],
            "mean_ms": statistics.mean(timings),
            "empty_results": empty,
        }
    return out


def run_phases(workdir: Path, n: int, seed: int, phases: list[str], per_api: int) -> dict:
    workdir.mkdir(parents=True, exist_ok=True)
    pin = _pin_single_core()
    results_path = workdir / "results.json"
    results = json.loads(results_path.read_text()) if results_path.exists() else {}
    results.update(
        {
            "size_files": n,
            "seed": seed,
            "single_core": pin,
            "environment": _environment(),
            "targets": {
                "cold_files_per_s": 500,
                "incremental_ms": 50,
                "query_p95_ms": 100,
            },
        }
    )
    for ph in phases:
        t0 = time.perf_counter()
        if ph == "gen":
            results["gen"] = phase_gen(workdir, n, seed)
        elif ph == "cold":
            results["cold"] = phase_cold(workdir, n, pin["affinity_pinned"])
        elif ph == "incremental":
            results["incremental"] = phase_incremental(workdir, n, pin["affinity_pinned"])
        elif ph == "queries":
            results["queries"] = phase_queries(workdir, n, seed, per_api, pin["affinity_pinned"])
        else:
            raise SystemExit(f"unknown phase {ph!r}")
        print(f"[{ph}] done in {time.perf_counter() - t0:.2f}s", flush=True)
        results_path.write_text(json.dumps(results, indent=2))
    return results


def _print_summary(results: dict) -> None:
    cold = results.get("cold", {})
    inc = results.get("incremental", {})
    q = results.get("queries", {})
    t = results["targets"]
    if cold:
        ok = cold["cold_files_per_s"] >= t["cold_files_per_s"]
        print(
            f"cold: {cold['cold_files_per_s']:.1f} files/s/core "
            f"({cold['cold_seconds']:.2f}s for {results['size_files']} files) "
            f"target >={t['cold_files_per_s']} -> {'PASS' if ok else 'MISS'}"
        )
    if inc:
        ok = inc["incremental_ms_max"] < t["incremental_ms"]
        print(
            f"incremental: median {inc['incremental_ms_median']:.1f} ms, "
            f"max {inc['incremental_ms_max']:.1f} ms, all={inc['incremental_ms']} "
            f"target <{t['incremental_ms']} ms -> {'PASS' if ok else 'MISS'}"
        )
    for api in ("where", "uses", "impact"):
        if api in q:
            a = q[api]
            ok = a["p95_ms"] < t["query_p95_ms"]
            print(
                f"{api}: p50 {a['p50_ms']:.2f} ms, p95 {a['p95_ms']:.2f} ms "
                f"(n={a['n']}, empty={a['empty_results']}) "
                f"target p95 <{t['query_p95_ms']} ms -> {'PASS' if ok else 'MISS'}"
            )


def selftest() -> int:
    """Harness acceptance: tiny repo, full flow, sane numbers, determinism."""
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(f"  [{'ok' if cond else 'FAIL'}] {msg}")
        ok = ok and cond

    with tempfile.TemporaryDirectory(prefix="glyphon-b5-selftest-") as td:
        tmp = Path(td)
        n, seed = SIZES["tiny"], DEFAULT_SEED
        # determinism: same seed -> byte-identical repos
        m1 = generate(tmp / "det1", n, seed)
        m2 = generate(tmp / "det2", n, seed)
        h1 = {
            p.relative_to(tmp / "det1").as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted((tmp / "det1").rglob("*.py"))
        }
        h2 = {
            p.relative_to(tmp / "det2").as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted((tmp / "det2").rglob("*.py"))
        }
        check(h1 == h2 and len(h1) == n, f"seeded generation deterministic ({n} files)")
        check(m1 == m2, "metadata deterministic")

        workdir = tmp / "work"
        results = run_phases(workdir, n, seed, ["gen", "cold", "incremental", "queries"], per_api=10)
        cold = results["cold"]
        check(cold["counts_match"], f"cold counts match generator meta {cold['expected']}")
        check(cold["report"]["unresolved"] == 0, "all synthetic refs resolved")
        check(
            math.isfinite(cold["cold_files_per_s"]) and cold["cold_files_per_s"] > 0,
            f"cold rate sane: {cold['cold_files_per_s']:.1f} files/s",
        )
        inc = results["incremental"]
        check(inc["single_file_updates"], "each incremental run indexed exactly 1 file")
        check(
            all(math.isfinite(v) and v > 0 for v in inc["incremental_ms"]),
            f"incremental timings sane: {inc['incremental_ms']}",
        )
        q = results["queries"]
        for api in ("where", "uses", "impact"):
            a = q[api]
            check(a["n"] == 10, f"{api}: ran {a['n']} queries")
            check(
                math.isfinite(a["p50_ms"]) and math.isfinite(a["p95_ms"]) and a["p50_ms"] <= a["p95_ms"],
                f"{api}: percentiles sane (p50 {a['p50_ms']:.2f} <= p95 {a['p95_ms']:.2f} ms)",
            )
        check(q["where"]["empty_results"] == 0, "where finds every queried symbol")
        check(results["single_core"]["affinity_pinned"], "single-core pinning active")
    print(f"SELFTEST {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--size", default="1k", help="tiny|1k|10k or an explicit file count")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--workdir", type=Path, default=None, help="shared dir for split phases")
    ap.add_argument("--phase", default="all", help="comma list: gen,cold,incremental,queries | all")
    ap.add_argument("--queries-per-api", type=int, default=QUERIES_PER_API)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    n = SIZES.get(args.size)
    if n is None:
        n = int(args.size)
    phases = ["gen", "cold", "incremental", "queries"] if args.phase == "all" else args.phase.split(",")
    if args.workdir is None:
        with tempfile.TemporaryDirectory(prefix=f"glyphon-b5-{args.size}-") as td:
            results = run_phases(Path(td), n, args.seed, phases, args.queries_per_api)
            _print_summary(results)
    else:
        results = run_phases(args.workdir, n, args.seed, phases, args.queries_per_api)
        _print_summary(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())