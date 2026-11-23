# B5 Index Performance — Results

Spec: [../../docs/specs/m1.3.md](../../docs/specs/m1.3.md) §2 · Targets
([../../docs/evaluation.md](../../docs/evaluation.md) B5): cold **≥500
files/s/core**, incremental single-file **<50 ms**, where/uses/impact
**p95 <100 ms** on 10k files. Qdrant vector bench is M4, not part of M1.3.

- Date: 2026-11-23
- Machine: Intel Core i9-8950HK @ 2.90GHz (12 cores), 29 GB RAM, Linux x86_64
- Versions: Python 3.14.5, ladybug 0.22.3, tree-sitter 0.27.0,
  tree-sitter-python 0.25.0, tree-sitter-typescript 0.23.2
- Single core: process pinned via `sched_setaffinity` to one CPU **and**
  Ladybug `CALL threads=1`; the harness itself never parallelizes.
- Seed: **20261123** (all runs; query name draw uses seed+1). Generator:
  `gen_repo.py` — N files × 10 functions, diamond (f0→{f1,f2}→f3), in-file
  chain f3→…→f9, cross-file from-import chain f9(k)→f0(k−1). Every ref is
  statically resolvable (verified: `unresolved == 0` on every cold run).
- Harness acceptance: `bench.py --selftest` → **SELFTEST PASS** (tiny 20-file
  repo: determinism, count match, sane timings, percentile ordering,
  single-file update correctness, single-core pinning).

## Verdict summary

| Measurement | Target | Result | Status |
|---|---|---|---|
| cold index, 1k files (post-fix) | ≥500 files/s/core | **5.4 files/s/core** | **MISS** (92×) |
| incremental single-file, 1k (post-fix) | <50 ms | **123.3 ms median / 153.6 ms max** | **MISS** (2.5×) |
| where p95, 1k indexed store | <100 ms | 12.81 ms | PASS |
| uses p95, 1k indexed store | <100 ms | 3.73 ms | PASS |
| impact p95, 1k indexed store | <100 ms | 5.54 ms | PASS |
| where p95, 10k (bulk-loaded shape-identical graph) | <100 ms | 51.96 ms | PASS |
| uses p95, 10k (bulk-loaded shape-identical graph) | <100 ms | 13.37 ms | PASS |
| impact p95, 10k (bulk-loaded shape-identical graph) | <100 ms | 141.84 ms | **MISS** (1.4×) |
| cold index, 10k files | ≥500 files/s/core | not completable in-session (O(N²) write path, ~2 h total projected; 6000/10000 measured) | **MISS / blocked** |

The sanctioned optimization (digest-keyed (bindings, imports) cache in
`graph.py resolve_ref`, M1.1 review minor #11) was applied and re-measured;
it helps (~12–14%) but cannot close the gap: the dominant cost is Ladybug
statement execution during a growing write workload, not Python-side
reparsing. Full profile evidence below. Per m1.3.md §4 this is reported as
honest miss-analysis with fix attempt.

## 1k raw numbers — before/after the sanctioned fix

Both runs: `bench.py --size 1k --seed 20261123`, fresh tmp workdirs,
single core, identical synthetic repo (1000 files / 10000 symbols / 10999
refs, all resolved; `counts_match: true` both runs).

### Cold index

| | seconds | files/s/core |
|---|---|---|
| baseline (per-ref reparse) | 210.911 | 4.741 |
| **with digest-keyed analysis cache** | **184.748** | **5.413** |

Improvement: 26.2 s (12.4%). Target ≥500 → **MISS**.

### Incremental single-file update (5 updates, append-a-function edits)

| | per-update ms | median | max |
|---|---|---|---|
| baseline | 182.43, 143.86, 149.74, 143.03, 141.15 | 143.86 | 182.43 |
| **with cache** | 153.57, 124.08, 121.15, 122.98, 123.25 | **123.25** | **153.57** |

Every update indexed exactly 1 file, skipped 999 (`single_file_updates:
true`). Target <50 ms → **MISS**.

### Queries on the 1k indexed store (120 per API, impact depth 3)

| API | p50 ms (base→cache) | p95 ms (base→cache) | max ms (cache) | empty |
|---|---|---|---|---|
| where | 2.225 → 2.168 | 13.565 → 12.812 | 32.380 | 0 |
| uses | 2.680 → 2.651 | 3.396 → 3.731 | 5.931 | 0 |
| impact | 4.485 → 4.440 | 5.132 → 5.545 | 8.221 | 0 |

All p95 <100 ms → **PASS** at 1k.

## The sanctioned fix (what changed in src)

`src/glyphon/graph.py`: added `_ANALYSIS_CACHE` — a bounded (256-entry) LRU
keyed by `(lang, sha256(source))` holding `(bindings, import_sites)`.
`resolve_ref` previously reparsed + re-ran `analyze_bindings` +
`analyze_imports` for EVERY ref (a file with 11 refs was parsed 22+ times
per index run: once per ref in `replace_file` and again in
`refresh_resolution`). The analysis is a pure function of the source bytes,
whose digest the File node already stores, so a cache hit is
behavior-identical to reparsing; a miss follows the exact former path
(hash-verified source recovery → parse → analyze). No signature, schema, or
resolution-rule changes.

Behavior-identity evidence: **full suite 160 passed** (154 frozen + 6 new B4)
and the resolution gate re-run after the change is byte-identical
(43/43 Python, 22/22 TS, precision 1.0000 both).

## Profile evidence (why the target is still missed)

cProfile + per-statement instrumentation (300–400-file cold runs, single
core) and direct query probes on the 1k store:

1. **Python-side reparse/reanalyze** (the sanctioned fix's target):
   `analyze_bindings` 1.41 s + `analyze_imports` 0.59 s + parse 0.53 s of a
   13.3 s / 200-file profile ≈ **19%** — removed by the cache (measured 12%
   at 1k, where it is a smaller share).
2. **Ladybug statement execution dominates and scales with DB size.**
   Per-template average latency, early (files <200) vs late (files ≥300) of
   a 400-file cold run:
   - `MERGE (r)-[:USES]->(s)`: 0.758 → 2.247 ms (47% of total runtime)
   - `MERGE (r)-[:IN_SYMBOL]->(s)`: 0.760 → 2.218 ms (18%)
   - `MERGE (f)-[:DEFINES]->(s)`: 0.352 → 0.629 ms (6.5%)
   - `MATCH (s:Symbol) WHERE s.file = $f` (rule-1 scan, no index on
     Symbol.file): 0.110 → 0.252 ms
   Per-file `replace_file` median: 18.4 ms (files 0–50) → 24.5 → 37.2 →
   52.6 → 65.7 ms (files 300–400): **per-file cost grows ~linearly with N ⇒
   cold index is ~O(N²)**.
3. **Not the existence check, not txn context, not buffer pool** (probed on
   the idle 1k store, 11k edges): idempotent USES MERGE 0.22 ms autocommit
   AND inside an explicit txn; 200 fresh-edge MERGE inserts in one txn
   median 0.22 ms with no growth; 300-file cold index with
   `buffer_pool_size=1GiB` vs default: 15.3 vs 16.1 files/s (no effect).
   The slowdown is tied to cumulative write state during the long sequence
   of per-file transactions (WAL/checkpoint/storage growth inside the
   engine), plus the unindexed `Symbol.file` / `Ref.file` scans.
4. **Incremental floor:** `index_repo` walks and content-hashes EVERY file
   on every run: measured **31.0 ms for 1000 files** (+5.8 ms stored-file
   query). At 10k files that floor alone is ≈310 ms — the <50 ms target is
   unreachable at 10k under the current full-walk design even with free
   resolution. The remaining ~86 ms at 1k is replace+refresh of the changed
   file and its affected importer (same statement costs as cold).

### Fix candidates beyond the sanctioned scope (NOT applied — reported for
the orchestrator/exit review)

- Secondary indexes on `Symbol.file` / `Ref.file` (or per-file symbol-list
  caching keyed by file digest) would remove the O(N) scans per ref.
- Batched/bulk writes and/or fewer transactions per file would attack the
  per-statement/write-state growth. Measured: `query_scaling.py` loads the
  SAME 1k graph shape via `COPY FROM CSV` in **1.2 s** vs the indexer's
  184.7 s (~154×), and the full 10k shape (100k symbols / 110k refs / 320k
  edges) in **9.1 s** (~1100 files/s equivalent). The engine CAN write at
  the target rate; the per-file transactional write path is the gap.
  (UNWIND MATCH+CREATE was also probed: it degrades like the indexer path —
  6.3 ms/edge at 10k vs 0.29 ms at 1k — so COPY, not UNWIND, is the bulk
  path to use.)
- mtime/size-based skip before content hashing (indexer.py) for the
  incremental floor.
All three touch contracts outside M1.3's sanctioned optimization and were
deliberately left for a future sprint.

## 10k

### Cold index feasibility (measured, not extrapolated hand-waving)

`bench.py --size 10k --phase gen,cold` was started (background, single core,
progress instrumented). Measured progress:

```
[gen] done in 0.53s
  cold progress: 500/10000 files in 28.3s (17.6 files/s so far)
  cold progress: 1000/10000 files in 109.7s (9.1 files/s so far)
  cold progress: 1500/10000 files in 253.0s (5.9 files/s so far)
  cold progress: 2000/10000 files in 401.1s (5.0 files/s so far)
  cold progress: 2500/10000 files in 628.7s (4.0 files/s so far)
  cold progress: 3000/10000 files in 822.9s (3.6 files/s so far)
  cold progress: 4000/10000 files in 1339.3s (3.0 files/s so far)
  cold progress: 5000/10000 files in 2018.2s (2.5 files/s so far)
  cold progress: 5500/10000 files in 2372.0s (2.3 files/s so far)
  cold progress: 6000/10000 files in 2774.3s (2.2 files/s so far)
```

Per-window rate decay: 17.6 → 6.1 (files 500–1000) → 3.4 (1000–1500) →
2.0 (2000–2500) → 1.2 files/s (5500–6000, ~805 ms/file). With the measured
linear per-file growth (§Profile), the remaining 4000 files project to
**~1+ additional hour**; a full 10k cold index is not completable within the
session budget. This is itself the B5 finding: the current write path does
not scale to the 10k target.

**Final state:** the background run was terminated by an external SIGTERM
(session shell cleanup, not a harness action) shortly after the 6000-file
checkpoint (~6000–6500/10000 files indexed; last logged checkpoint
6000/10000 in 2774.3 s). The partial store is preserved at
`/tmp/opencode/b5-10k/store-cold` (per-file transactions ⇒ consistent prefix,
but incomplete — NOT usable for 10k target measurements); log at
`/tmp/opencode/b5-10k.log`. The measured scaling evidence above stands
independently of the run's completion.

### 10k queries (supplementary probe, clearly labeled)

Because the indexer cannot produce a 10k store in-session,
`eval/b5/query_scaling.py` bulk-loads a **shape-identical** 10k graph (same
schema, same deterministic ids from `graph.symbol_id`/`ref_id`, same
extraction ranges from the pack, same USES/IN_SYMBOL/DEFINES/IMPORTS edges
the indexer stores for this repo) via `COPY FROM CSV`, then runs the SAME
query mix (120 per API, seed+1, impact depth 3) against `read.py`.

Validity control: at 1k the bulk graph was verified against the real
indexer-produced store — all 8 node/edge counts equal, the full 10999-tuple
USES set equal, and where/uses/impact results identical for 30 sampled names
(**VERIFY PASS**, re-verified after the final loader rewrite). The probe
measures the READ side at 10k scale; it does not measure the indexer write
path.

10k bulk load: 9.1 s total (files 0.07 s, symbols 0.31 s, refs 0.29 s,
defines 0.46 s, in_symbol 0.19 s, uses 0.20 s, imports 0.04 s; counts:
10000 files / 100000 symbols / 109999 refs / 100000 DEFINES / 109999
IN_SYMBOL / 109999 USES / 9999 IMPORTS).

### 10k query results (verbatim, 120 queries per API, single core)

```
where: p50 9.94 ms, p95 51.96 ms (n=120, empty=0, max 53.94)
uses: p50 11.69 ms, p95 13.37 ms (n=120, empty=0, max 87.97)
impact: p50 28.97 ms, p95 141.84 ms (n=120, empty=0, max 152.16)
```

| API | p50 ms | p95 ms | target p95 <100 ms | status |
|---|---|---|---|---|
| where | 9.94 | 51.96 | <100 | **PASS** |
| uses | 11.69 | 13.37 | <100 | **PASS** |
| impact | 28.97 | 141.84 | <100 | **MISS** (1.42×) |

`impact` miss analysis: each BFS layer runs a USES join plus a
`MATCH (s:Symbol) WHERE s.name_path IN $names` scan over all 100k symbols
(no index on name_path); depth-3 queries with wide frontiers (cross-file
chain roots fn_k_0) stack 3–4 such scans, producing the 141.84 ms p95.
where/uses pay one scan each and stay under target.

**Layout caveat (honesty):** a COPY-loaded store has a different physical
layout than an incrementally-indexed one. At 1k the same query mix measured
impact p95 5.54 ms on the indexed store vs 20.89 ms on the bulk store
(~3.8× layout variance; where/uses varied <1.5×). The 10k impact p95 on a
fully indexer-produced store could therefore land on either side of the
100 ms target; the number above is the measured bulk-layout value, reported
verbatim as the available evidence. where/uses pass with margin in both
layouts.

## Reproduce

```
uv run python eval/b5/bench.py --selftest
uv run python eval/b5/bench.py --size 1k --workdir /tmp/b5-1k
uv run python eval/b5/bench.py --size 10k --phase gen,cold --workdir /tmp/b5-10k
uv run python eval/b5/bench.py --size 10k --phase incremental,queries --workdir /tmp/b5-10k
uv run python eval/b5/query_scaling.py --size 1k --verify-against /tmp/b5-1k
uv run python eval/b5/query_scaling.py --size 10k --out /tmp/b5-10k-queries.json
```

Raw machine-readable results: `/tmp/opencode/b5-1k-baseline/results.json`,
`/tmp/opencode/b5-1k-cached/results.json`,
`/tmp/opencode/b5-10k-queries.json` (session tmp dirs).
---

# M1.4 re-measurement — write-path fixes (2026-11-23, same machine/seed)

Spec: [../../docs/specs/m1.4.md](../../docs/specs/m1.4.md). Same harness
(`bench.py`, unchanged), same seed **20261123**, single core (affinity pin +
`CALL threads=1`), 120 queries/API, impact depth 3. "Before" = M1.3 numbers
above (10k incremental "before" is a fresh probe of the pre-M1.4 code on a
bulk-loaded 10k store, this session: **904.7 ms** single-file update).
"After" = final M1.4 code; every run below was produced by `index_repo`
itself (the 10k store is indexer-produced via the new bulk cold path, not a
supplementary loader).

## Verdict summary (after M1.4)

| Measurement | Target | Before (M1.3) | After (M1.4) | Status |
|---|---|---|---|---|
| cold index, 1k files | ≥500 files/s/core | 5.413 | **621.6** (1.61 s) | **PASS** (115×) |
| cold index, 10k files | ≥500 files/s/core | not completable (~2 h projected; decay to 2.2 files/s at 6000) | **634.1** (15.77 s) | **PASS** |
| incremental single-file, 1k | <50 ms | 123.25 ms median / 153.57 max | **26.9 ms median / 81.7 max** | **MISS on max** (median passes; first-run cold-connection cost) |
| incremental single-file, 10k | <50 ms | 904.7 ms (probe, pre-M1.4 code) | **62.1 ms median / 172.1 max** | **MISS** (1.24× median, 3.4× max; 14.6× faster) |
| where p95, 1k | <100 ms | 12.81 (indexed store) | 3.08 (bulk store) | PASS |
| uses p95, 1k | <100 ms | 3.73 (indexed store) | 3.67 (bulk store) | PASS |
| impact p95, 1k | <100 ms | 5.54 (indexed store) | 1.95 (bulk store) | PASS |
| where p95, 10k | <100 ms | 51.96 (bulk-loaded) | **16.48** (indexer bulk) | PASS |
| uses p95, 10k | <100 ms | 13.37 (bulk-loaded) | **18.34** (indexer bulk) | PASS |
| impact p95, 10k | <100 ms | 141.84 (bulk-loaded) | **6.17** (indexer bulk) | **PASS** (23×) |

Raw per-update timings (ms): 1k `[81.71, 28.65, 26.93, 25.64, 26.91]`;
10k `[172.15, 63.78, 61.39, 61.23, 62.12]`. Every update indexed exactly 1
file, skipped the rest (`single_file_updates: true` both sizes). Query
p50s at 10k: where 15.72, uses 17.38, impact 4.81; empty results 0 everywhere.

## What changed (src)

1. **Bulk cold path** (`bulk.py` new; `indexer.py` dispatch): on an EMPTY
   graph, extract all files once (analysis runs on the same tree), resolve
   every ref through the SAME rule engine as `resolve_ref`
   (`resolve._resolve_core` via the new map-backed `resolve.MapResolver`),
   stage CSVs, `COPY FROM CSV` into all 7 tables (the query_scaling-proven
   statements; deterministic `symbol_id`/`ref_id` unchanged), then re-resolve
   all stored refs in one verification pass (three single scans; diff-only
   writes — measured 0 diffs). Non-empty graph ⇒ the per-file transactional
   path, unchanged semantics. COPY maintains the FTS index (probed).
2. **Secondary indexes: NOT supported** (probe below) ⇒ Python-side maps +
   edge traversal: `resolve_ref` rule-1/rule-2 lookups traverse
   `File-[:DEFINES]->Symbol` (0.08 ms) instead of scanning `Symbol.file`
   (8.5 ms) — every stored symbol has exactly one DEFINES edge, so the
   candidate set is identical. `impact` uses a `name_path→id` map built from
   ONE scan, cached on the Graph and invalidated by every symbol write
   (`replace_file`/`remove_file`/bulk).
3. **mtime/size skip** (`indexer.py`, `graph.py`): File gains `size INT64`
   (idempotent `ALTER TABLE ADD` migration for old stores, probed). Walk is
   a single-stat `os.scandir` pass returning (rel, mtime_ns, size); both
   match ⇒ skip WITHOUT reading/hashing; either differs ⇒ hash, and the
   hash stays the correctness anchor. `stale_files` unchanged (hash-based).
4. **Per-file write path**: UNWIND-batched node CREATEs, per-row edge
   CREATEs after the detach-delete (MERGE-equivalent, ~1.5–2× cheaper),
   traversal-based foreign-ref reset + symbol delete; diff-only
   `refresh_resolution` (optional stored-row/current-state inputs, returns
   unresolved count); write-invalidated file-map and per-file stored-ref
   caches remove the repeat full scans from warm incremental runs.

## Index-support probe (ladybug 0.22.3, verbatim errors)

```
CREATE INDEX idx_symbol_file ON Symbol(file)
  -> Parser exception: Invalid input < ON>: expected rule iC_CreateIndex
CREATE INDEX idx_symbol_file FOR (s:Symbol) ON (s.file)
  -> Binder exception: HASH indexes are currently supported only on node primary keys.
CALL CREATE_INDEX('Symbol', 'file')
  -> Catalog exception: function CREATE_INDEX does not exist.
ALTER TABLE File ADD size INT64        -> SUPPORTED (used for migration)
ALTER TABLE File ADD size (duplicate)  -> "File table already has property size."
```

⇒ No secondary indexes on Symbol.file / Ref.file / Symbol.name_path.
Fallback choice (measured): a per-call full-scan map costs **113.6 ms p50**
(100k rows materialized) — over the 100 ms target by itself — so impact uses
the map built ONCE and cached until the next symbol write (all symbol
writers invalidate; the suite does no raw symbol writes). Per-layer
`name_path IN $names` scans were also measured (12.8 ms @10 names, 120 ms
@200, 457 ms @800 — linear in frontier size); the cached map removes that
wide-frontier cliff entirely (impact p95 6.17 ms, max 15.2 ms at 1k).

## Shape identity gate (m1.4 §2.1) — PASS

`eval/b5/shape_gate.py` (new): bulk-produced 1k graph vs per-file-produced
1k graph, same seed, reusing `query_scaling.verify` verbatim:

```
bulk: 1.48s (674.2 files/s) indexed=1000 symbols=10000 refs=10999 unresolved=0
per-file: 19.74s (50.7 files/s) indexed=1000 symbols=10000 refs=10999 unresolved=0
  verify files: bulk=1000 indexed=1000 OK
  verify symbols: bulk=10000 indexed=10000 OK
  verify refs: bulk=10999 indexed=10999 OK
  verify resolved: bulk=10999 indexed=10999 OK
  verify defines: bulk=10000 indexed=10000 OK
  verify in_symbol: bulk=10999 indexed=10999 OK
  verify uses: bulk=10999 indexed=10999 OK
  verify imports: bulk=999 indexed=999 OK
  verify USES tuple set: OK (10999 tuples)
  verify query results (30 names x where/uses/impact): OK
SHAPE IDENTITY PASS
```

`query_scaling.py --size 1k --verify-against <1k bench workdir>` also
re-verified PASS after its File CSV gained the size column. New pytest
coverage: `tests/m1/test_m14.py` (15 cases: dispatch, canonical+chain shape
identity incl. full record dumps, Python/TS ground truth through bulk,
mixed-state per-file guarantee, size storage+migration, skip-without-read,
same-mtime/size forgery detected by stale_files, incremental-after-bulk,
impact-map invalidation). Full suite: **175 passed** (160 frozen + 15 new);
resolution gate re-run through the bulk path: **PASS** (43/43 Python, 22/22
TS, precision 1.0000 both); `bench.py --selftest`: **SELFTEST PASS**.

## Incremental miss analysis (honest, with profile)

Target <50 ms (max of 5 updates) is MISSED at both sizes: 1k max 81.7 ms
(median 26.9 passes), 10k max 172.1 ms / median 62.1 ms. Instrumented
breakdown at 10k (single core, final code):

| Component | warm run | first run (fresh connection) |
|---|---|---|
| walk + stat (10k files, one syscall each) | 27–28.5 ms | 28.5 ms |
| stored File-map query (cache miss) | 0 (cached) | 19.7 ms |
| replace_file (detach-delete + FTS + UNWIND creates + edges + resolution) | 18–19.5 ms | 78.1 ms (statement prepare / engine warm-up) |
| refresh written file (diff-only) | 2.6–3.3 ms | 3.0 ms |
| refresh importer (11 set_resolved + imports) | 6.6–7.3 ms | 11.5 ms |
| affected-ref scans (cache miss) | 0 (cached) | 20.7 ms |
| IMPORTS-neighbor + unresolved selection | 1.4 ms | 6.2 ms |
| **total** | **~62 ms** | **~174 ms** |

Structural floor: the mtime/size skip removed the ~310 ms hash floor and
the scandir walk removed the ~230 ms pathlib walk, but (a) change detection
still requires ONE stat per file (≈27 ms at 10k — kernel cost, irreducible
without an index or watcher), and (b) the M1.1 per-file contract
(detach-delete + recreate + FTS maintenance + reset/refresh of affected
importers) costs ≈30 ms of engine statements at 10k with no secondary
indexes. 27 + 30 ≈ 57 ms > 50 ms before any selection queries; the gate's
max-of-5 additionally includes the first update on the harness's fresh
connection, where statement preparation + cache-miss scans add ≈110 ms.
No target or test was weakened; the remaining gap is reported for the exit
review. (Further warm-run shaving is possible — e.g. diff-only importer
refresh — but cannot move the max below the cold-connection floor.)

## Layout caveat (honesty, unchanged from M1.3)

The 10k store is now produced by the indexer's own bulk COPY path — the
same physical layout class as M1.3's supplementary bulk-loaded probe, NOT
an incrementally-built store. M1.3 measured ~3.8× impact layout variance at
1k between layouts; the 1k "after" query numbers above are on the bulk
layout (M1.3's were on the indexed layout). where/uses/impact pass with
wide margin on the measured layout at both sizes; a fully-incremental 10k
store remains infeasible in-session (per-file path: 50.7 files/s at 1k,
still degrading with N), which is exactly why the bulk path exists.

## Reproduce (M1.4)

```
uv run pytest -q                                   # 175 passed
uv run python eval/m1_resolution/run.py            # RESOLUTION GATE: PASS
uv run python eval/b5/bench.py --selftest          # SELFTEST PASS
uv run python eval/b5/shape_gate.py                # SHAPE IDENTITY PASS
uv run python eval/b5/bench.py --size 1k --workdir /tmp/opencode/m14-b5-1k-final
uv run python eval/b5/bench.py --size 10k --phase gen,cold --workdir /tmp/opencode/m14-b5-10k-final
uv run python eval/b5/bench.py --size 10k --phase incremental,queries --workdir /tmp/opencode/m14-b5-10k-final
uv run python eval/b5/query_scaling.py --size 1k --verify-against /tmp/opencode/m14-b5-1k-final
```

Raw machine-readable results: `/tmp/opencode/m14-b5-1k-final/results.json`,
`/tmp/opencode/m14-b5-10k-final/results.json`,
`/tmp/opencode/m14-qscale-1k.json` (session tmp dirs).
