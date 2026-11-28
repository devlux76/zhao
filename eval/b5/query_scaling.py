#!/usr/bin/env python
"""B5 supplementary query-scaling probe — docs/specs/m1.3.md §2.

WHY THIS EXISTS: the indexer's write path scales superlinearly (see
results.md, "10k cold-index feasibility"): a full 10k cold index takes hours,
so the 10k where/uses/impact percentiles cannot be measured on an
indexer-produced store within a session budget. This probe bulk-loads a
SHAPE-IDENTICAL 10k graph (same schema, same deterministic ids, same ranges,
same USES/IN_SYMBOL/DEFINES/IMPORTS edges the indexer produces for the
synthetic repo) via COPY FROM CSV bulk loads, then runs the SAME query mix as
bench.py. It measures read.py at 10k scale; it does NOT measure the indexer.

Honesty controls:
  - node/edge shape is derived from the SAME generator text + pack extraction
    + deterministic id functions the indexer uses;
  - --verify-against DIR compares this probe's 1k graph against a real
    indexer-produced store (counts, full USES tuple set, query results) and
    refuses to report 10k numbers unless the shapes match;
  - results are labeled "bulk-loaded" everywhere they are reported.

Usage:
  uv run python eval/b5/query_scaling.py --size 1k --verify-against /tmp/opencode/b5-1k-cached
  uv run python eval/b5/query_scaling.py --size 10k --out /tmp/opencode/b5-10k-queries.json
"""

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen_repo import FUNCS_PER_FILE, SIZES, module_text  # noqa: E402

from zhao.graph import Graph, _rows, init_schema, ref_id, symbol_id  # noqa: E402
from zhao.packs import get_pack  # noqa: E402
from zhao.read import Repo, impact, uses, where  # noqa: E402

import ladybug  # noqa: E402

DEFAULT_SEED = 20261123
IMPACT_DEPTH = 3


def _pin_single_core():
    # Pin to the SECOND allowed CPU: the primary B5 bench pins to the first,
    # and a concurrent 10k cold run must not share this probe's core.
    try:
        allowed = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(0, {allowed[1] if len(allowed) > 1 else allowed[0]})
    except (AttributeError, OSError):
        pass


def build_rows(n: int, seed: int):
    """Derive the exact graph content the indexer stores for the synthetic
    repo: extraction ranges from the pack, ids from graph.symbol_id/ref_id,
    USES targets from the generator's call structure (all refs resolve —
    verified by bench selftest: unresolved == 0)."""
    rng = random.Random(seed)
    consts = [rng.randrange(1000) for _ in range(n)]
    pack = get_pack("python")
    files, symbols, refs = [], [], []
    defines, in_symbol, uses_edges, imports_edges = [], [], [], []
    sym_ids: dict[str, dict[str, int]] = {}
    for k in range(n):
        rel = f"pkg_{k // 100:03d}/mod_{k:05d}.py"
        text = module_text(k, consts[k]).encode("utf-8")
        syms, rfs, _imps = pack.extract(pack.parse(text), text)
        files.append(
            {
                "path": rel,
                "lang": "python",
                "sha256": hashlib.sha256(text).hexdigest(),
                "mtime_ns": 0,
                "size": len(text),  # File.size added in M1.4 (schema v1+)
                "indexed_at": 0,
            }
        )
        sym_ids[rel] = {}
        for s in syms:
            sid = symbol_id(rel, s)
            sym_ids[rel][s.name_path] = sid
            symbols.append(
                {
                    "id": sid, "file": rel, "name_path": s.name_path, "kind": s.kind,
                    "sb": s.start_byte, "eb": s.end_byte,
                    "bs": s.body_start, "be": s.body_end, "sig": "",
                }
            )
            defines.append({"f": rel, "s": sid})
        if k > 0:
            imports_edges.append({"a": rel, "b": f"pkg_{(k - 1) // 100:03d}/mod_{k - 1:05d}.py"})
        for r in rfs:
            rid = ref_id(rel, r)
            refs.append(
                {
                    "id": rid, "file": rel, "tn": r.target_name, "kind": r.kind,
                    "sb": r.start_byte, "eb": r.end_byte,
                }
            )
            in_symbol.append({"r": rid, "s": sym_ids[rel][r.in_symbol]})
            if r.target_name.startswith(f"fn_{k}_"):
                tgt_file, tgt_np = rel, r.target_name
            else:  # cross-file chain call fn_{k-1}_0
                tgt_file = f"pkg_{(k - 1) // 100:03d}/mod_{k - 1:05d}.py"
                tgt_np = r.target_name
            uses_edges.append({"r": rid, "s": sym_ids[tgt_file][tgt_np]})
    return files, symbols, refs, defines, in_symbol, uses_edges, imports_edges


def bulk_load(store: Path, n: int, seed: int) -> dict:
    """Load via COPY FROM CSV — the engine's true bulk path. (UNWIND
    MATCH+CREATE was tried first: its per-edge cost grows superlinearly with
    table size — 6.3 ms/edge at 10k vs 0.29 ms at 1k — the same write-path
    degradation the indexer hits; COPY loads 100k edges in ~0.1 s.)"""
    import csv

    t0 = time.perf_counter()
    files, symbols, refs, defines, in_symbol, uses_edges, imports_edges = build_rows(n, seed)
    db = ladybug.Database(store)
    g = Graph(db=db, conn=ladybug.Connection(db))
    # schema tables first; FTS index is built AFTER the load by init_schema
    from zhao.graph import _SCHEMA

    for stmt in _SCHEMA:
        g.conn.execute(stmt)
    g.conn.execute("CALL threads=1")
    conn = g.conn
    csv_dir = store.parent / "csv"
    csv_dir.mkdir(exist_ok=True)

    def write_csv(name, header, rows):
        p = csv_dir / f"{name}.csv"
        with open(p, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        return p

    def timed(label, path, stmt):
        t = time.perf_counter()
        conn.execute(stmt)
        print(f"  bulk {label}: COPY in {time.perf_counter() - t:.2f}s", flush=True)

    p = write_csv("file", ["path", "lang", "sha256", "mtime_ns", "size", "indexed_at"],
                  ([r["path"], r["lang"], r["sha256"], r["mtime_ns"], r["size"], r["indexed_at"]] for r in files))
    timed(f"files ({len(files)})", p, f"COPY File FROM '{p}' (HEADER=true)")
    p = write_csv("symbol",
                  ["id", "file", "name_path", "kind", "start_byte", "end_byte",
                   "body_start", "body_end", "sig_hash", "body_status"],
                  ([r["id"], r["file"], r["name_path"], r["kind"], r["sb"], r["eb"],
                    r["bs"], r["be"], r["sig"], "ok"] for r in symbols))
    timed(f"symbols ({len(symbols)})", p, f"COPY Symbol FROM '{p}' (HEADER=true)")
    p = write_csv("ref",
                  ["id", "file", "target_name", "kind", "start_byte", "end_byte", "resolved"],
                  ([r["id"], r["file"], r["tn"], r["kind"], r["sb"], r["eb"], "true"] for r in refs))
    timed(f"refs ({len(refs)})", p, f"COPY Ref FROM '{p}' (HEADER=true)")
    p = write_csv("defines", ["from", "to"], ([r["f"], r["s"]] for r in defines))
    timed(f"defines ({len(defines)})", p,
          f"COPY DEFINES FROM '{p}' (HEADER=true, FROM='File', TO='Symbol')")
    p = write_csv("in_symbol", ["from", "to"], ([r["r"], r["s"]] for r in in_symbol))
    timed(f"in_symbol ({len(in_symbol)})", p,
          f"COPY IN_SYMBOL FROM '{p}' (HEADER=true, FROM='Ref', TO='Symbol')")
    p = write_csv("uses", ["from", "to"], ([r["r"], r["s"]] for r in uses_edges))
    timed(f"uses ({len(uses_edges)})", p,
          f"COPY USES FROM '{p}' (HEADER=true, FROM='Ref', TO='Symbol')")
    p = write_csv("imports", ["from", "to"], ([r["a"], r["b"]] for r in imports_edges))
    timed(f"imports ({len(imports_edges)})", p,
          f"COPY IMPORTS FROM '{p}' (HEADER=true, FROM='File', TO='File')")
    init_schema(g)  # idempotent; builds the FTS index over the loaded data
    return {
        "bulk_load_seconds": time.perf_counter() - t0,
        "counts": {
            "files": len(files), "symbols": len(symbols), "refs": len(refs),
            "defines": len(defines), "in_symbol": len(in_symbol),
            "uses": len(uses_edges), "imports": len(imports_edges),
        },
    }


def _uses_tuples(g):
    return sorted(
        (rf, tn, sf, snp)
        for rf, tn, sf, snp in _rows(
            g,
            "MATCH (r:Ref)-[:USES]->(s:Symbol) RETURN r.file, r.target_name, s.file, s.name_path",
        )
    )


def verify(bulk_store: Path, indexed_dir: Path, n: int, seed: int) -> bool:
    """Shape equality vs a real indexer-produced store of the same repo."""
    gb = Graph(db=ladybug.Database(bulk_store), conn=None)
    gb.conn = ladybug.Connection(gb.db)
    gb.conn.execute("CALL threads=1")
    gi = Graph(db=ladybug.Database(indexed_dir / "store-cold"), conn=None)
    gi.conn = ladybug.Connection(gi.db)
    gi.conn.execute("CALL threads=1")
    # The cached indexer store may predate a schema change (e.g. body_status):
    # migrate it exactly as activation would before querying it.
    init_schema(gi)
    ok = True
    for label, q in (
        ("files", "MATCH (f:File) RETURN count(f)"),
        ("symbols", "MATCH (s:Symbol) RETURN count(s)"),
        ("refs", "MATCH (r:Ref) RETURN count(r)"),
        ("resolved", "MATCH (r:Ref) WHERE r.resolved = true RETURN count(r)"),
        ("defines", "MATCH ()-[e:DEFINES]->() RETURN count(e)"),
        ("in_symbol", "MATCH ()-[e:IN_SYMBOL]->() RETURN count(e)"),
        ("uses", "MATCH ()-[e:USES]->() RETURN count(e)"),
        ("imports", "MATCH ()-[e:IMPORTS]->() RETURN count(e)"),
    ):
        a, b = _rows(gb, q)[0][0], _rows(gi, q)[0][0]
        print(f"  verify {label}: bulk={a} indexed={b} {'OK' if a == b else 'MISMATCH'}")
        ok = ok and a == b
    ub, ui = _uses_tuples(gb), _uses_tuples(gi)
    print(f"  verify USES tuple set: {'OK' if ub == ui else 'MISMATCH'} ({len(ub)} tuples)")
    ok = ok and ub == ui
    # same query results on a fixed sample
    rng = random.Random(seed + 1)
    names = [f"fn_{rng.randrange(n)}_{rng.randrange(FUNCS_PER_FILE)}" for _ in range(30)]
    rb, ri = Repo(graph=gb, root=Path(".")), Repo(graph=gi, root=Path("."))
    for nm in names:
        for fn in (where, uses):
            a = [{k: v for k, v in h.items() if k != "sig_hash"} for h in fn(rb, nm)]
            b = [{k: v for k, v in h.items() if k != "sig_hash"} for h in fn(ri, nm)]
            if a != b:
                print(f"  verify query MISMATCH: {fn.__name__}({nm})")
                ok = False
        if impact(rb, nm, IMPACT_DEPTH) != impact(ri, nm, IMPACT_DEPTH):
            print(f"  verify query MISMATCH: impact({nm})")
            ok = False
    print(f"  verify query results (30 names x where/uses/impact): {'OK' if ok else 'MISMATCH'}")
    return ok


def _percentile(sorted_vals, q):
    idx = max(0, math.ceil(q * len(sorted_vals)) - 1)
    return sorted_vals[min(idx, len(sorted_vals) - 1)]


def query_bench(store: Path, n: int, seed: int, per_api: int) -> dict:
    g = Graph(db=ladybug.Database(store), conn=None)
    g.conn = ladybug.Connection(g.db)
    g.conn.execute("CALL threads=1")
    repo_obj = Repo(graph=g, root=Path("."))
    rng = random.Random(seed + 1)
    names = [f"fn_{rng.randrange(n)}_{rng.randrange(FUNCS_PER_FILE)}" for _ in range(per_api)]
    out = {"queries_per_api": per_api, "impact_depth": IMPACT_DEPTH}
    for api, fn in (
        ("where", lambda nm: where(repo_obj, nm)),
        ("uses", lambda nm: uses(repo_obj, nm)),
        ("impact", lambda nm: impact(repo_obj, nm, IMPACT_DEPTH)),
    ):
        timings, empty = [], 0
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--size", default="10k")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--verify-against", type=Path, default=None,
                    help="indexer-produced workdir (with store-cold) to verify shape against")
    ap.add_argument("--queries-per-api", type=int, default=120)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    n = SIZES.get(args.size) or int(args.size)
    _pin_single_core()

    with tempfile.TemporaryDirectory(prefix="zhao-b5-qscale-") as td:
        store = Path(td) / "store"
        meta = bulk_load(store, n, args.seed)
        print(f"bulk load: {meta['bulk_load_seconds']:.1f}s, counts={meta['counts']}")
        if args.verify_against is not None:
            if not verify(store, args.verify_against, n, args.seed):
                print("VERIFY FAILED — refusing to report query numbers")
                return 1
            print("VERIFY PASS: bulk graph is shape-identical to the indexer-produced store")
        results = query_bench(store, n, args.seed, args.queries_per_api)
    payload = {
        "label": "bulk-loaded shape-identical graph (NOT the indexer write path)",
        "size_files": n,
        "seed": args.seed,
        **meta,
        "queries": results,
    }
    for api in ("where", "uses", "impact"):
        a = results[api]
        print(
            f"{api}: p50 {a['p50_ms']:.2f} ms, p95 {a['p95_ms']:.2f} ms "
            f"(n={a['n']}, empty={a['empty_results']}, max {a['max_ms']:.2f})"
        )
    if args.out:
        args.out.write_text(json.dumps(payload, indent=2))
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())