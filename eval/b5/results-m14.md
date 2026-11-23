# B5 Results — M1.4 (write-path fixes + bounded incremental attempt)

M1.3 baseline and diagnosis: [results.md](results.md). Same machine/seed (20261123), single core.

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

---

# M1.4 bounded perf attempt — incremental single-file (2026-11-23, same machine/seed)

One bounded sprint at the last B5 miss: incremental single-file at 10k,
median 62.1 ms vs target <50 ms. Scope = the four sanctioned candidates
(measure each, keep only what helps); no target/test/spec weakened; harness
unchanged; **no commits**. Method: a pristine warm 10k store built once via
the bulk cold path (`bench.py --size 10k --phase gen,cold`), then
micro-benchmarks of `replace_file`/refresh variants on **copies** (one
Ladybug `Database` handle per process at a time), statement-level timing via
a `conn.execute` wrapper, single core (affinity pin + `CALL threads=1`).

## Per-candidate measurements (warm 10k store)

**Baseline profile (instrumented, current M1.4 code):** warm update wall
median **62.9 ms** = walk+stat **27.7 ms** + `conn.execute` sum **27.0 ms**
+ ~8 ms other Python (row fetch / parse / hash). Largest execute items:
`del_symbols` 4.96 ms, `del_refs` 3.99 ms, importer `set_resolved`×11
(merge 2.82 + exist 0.48 + set-true ~0.7), resolution reads (`read_syms`
2.71 + `read_file_meta` 1.80), edge CREATEs ~3.1 ms.

1. **UNWIND edge CREATEs (candidate 1) — REJECTED, catastrophic.** One
   UNWIND `MATCH…CREATE` per edge table (DEFINES/USES/IN_SYMBOL, ~11–12 rows
   each) + batched `SET resolved` for the tiny single-file delta: full-update
   median **4256 ms vs 61.2 ms baseline (~70× worse)**. Confirms M1.3's
   UNWIND-MATCH degradation — it is NOT confined to 100k-edge cumulative
   cold scale; it bites a ~35-edge warm delta too. Per-row CREATE kept.
2. **FTS cost (candidate 2) — STRUCTURAL, no cheaper engine path.**
   `del_symbols` with FTS **4.99 ms** vs with the FTS index dropped
   (`CALL DROP_FTS_INDEX`, probe-only copy) **0.49 ms** ⇒ **FTS delete
   ≈ 4.5 ms** for 11 symbols. Full update with FTS 63.8 ms vs without
   58.2 ms ⇒ total FTS churn ≈ 5.5 ms (delete 4.5 + insert ~1). One-symbol
   delete+recreate ≈ **1.0 ms**. ladybug 0.22.3 FTS exposes only
   `CREATE_FTS_INDEX` / `DROP_FTS_INDEX` / `QUERY_FTS_INDEX`;
   `REBUILD_/UPDATE_/OPTIMIZE_FTS_INDEX` all → "function does not exist"
   (probed). FTS is auto-maintained on node DML; there is no cheaper update
   primitive. The only way to cut it is to not delete/recreate unchanged
   symbols (diff-based `replace_file`, M2 carryover — out of scope here).
3. **Affected-importer refresh (candidate 3) — APPLIED, ~3 ms.** Diff-only
   via the existing `refresh_resolution(current=…)` mechanism: read each
   affected ref's current USES target by **single-PK lookup** and skip the
   redundant idempotent rewrites. A batched `WHERE r.id IN $rids` read was
   tried first and is **net-negative**: ladybug `IN $list` is a ~2.1 ms scan
   even on the primary key (probed: PK-node-only 2.14 ms, PK+USES 2.20 ms),
   whereas a single-PK USES lookup is **0.053 ms** (11-ref loop 0.59 ms).
   Statement effect: importer `set_resolved` 11→1 (merge 2.82→0.40 ms).
   Micro-bench warm median **62.9→59.9 ms**. Every ref is still re-resolved;
   only idempotent writes are skipped ⇒ final state identical (shape gate
   re-verified). Also probed: `del_refs` (~4.4 ms) is the unindexed
   `Ref.file` scan; a PK-`IN` delete variant gave no gain (61.8 vs 61.2 ms).
4. **Connection warmup (candidate 4) — NOTED, harness unchanged.**
   `bench.py phase_incremental` opens a **fresh connection** (`_open`) per
   phase; the first update on it costs ~174–176 ms (statement prepare +
   cache-miss scans) vs ~58–64 ms warm. Median-of-5 is the gate metric; the
   harness was not touched to hide this.

## What changed (src)

`src/glyphon/indexer.py` only (+21/−1): the affected-importer refresh now
reads current USES targets per-ref (single-PK) and passes them as `current`
to `refresh_resolution` (candidate 3). No signature, schema, resolution-rule,
transaction-semantics, freshness-invariant or deterministic-id change.

## Final incremental numbers (verbatim, bench.py, seed 20261123, 5 updates)

```
1k  (gen,cold,incremental,queries):
incremental: median 22.7 ms, max 79.5 ms,
  all=[79.52976299930015, 25.21071299997857, 22.109608999016928,
       22.72426700073993, 22.108323999418644]  target <50 ms -> MISS
cold: 635.3 files/s/core (1.57s) counts_match=true unresolved=0

10k (gen,cold then incremental,queries):
incremental: median 61.8 ms, max 176.2 ms,
  all=[176.17498600156978, 63.55889000042225, 61.58100899847341,
       60.340102998452494, 61.75227999847266]  target <50 ms -> MISS
cold: 636.8 files/s/core (15.70s) counts_match=true unresolved=0

10k repeat (incremental only, same store, run-to-run variance):
incremental: median 59.3 ms, max 174.5 ms,
  all=[174.5331729980535, 60.842196999146836, 59.28989099993487,
       57.88545899849851, 58.741367000038736]  target <50 ms -> MISS
```

Every update indexed exactly 1 file, skipped the rest
(`single_file_updates: true` both sizes). Warm-update median at 10k is
~59–62 ms (±2 ms run variance); the max is the fresh-connection first update.

Queries (120/API, impact depth 3, all p95 <100 ms → PASS):
```
1k : where p50 2.32 p95 2.93 | uses p50 2.82 p95 3.38 | impact p50 1.31 p95 1.72
10k: where p50 16.02 p95 16.69 | uses p50 17.48 p95 20.75 | impact p50 4.92 p95 6.31
```
(10k impact max 166.55 ms is a single wide-frontier outlier; p95 is the gate.)

## Acceptance (verbatim)

```
uv run pytest -q                          -> 175 passed in 88.29s (0:01:28)
uv run python eval/m1_resolution/run.py   -> RESOLUTION GATE: PASS
    python: files=14 refs=58 resolvable=43 resolved=43 correct=43
            precision=1.0000 recall=1.0000 ; typescript: 22/22 precision=1.0000
uv run python eval/b5/bench.py --selftest -> SELFTEST PASS
uv run python eval/b5/shape_gate.py       -> SHAPE IDENTITY PASS
    (bulk 1.47s / per-file 22.19s; all 8 counts + USES tuple set + 30-name
     where/uses/impact results equal)
```

## Honest conclusion — STRUCTURAL MISS (target not met)

Incremental single-file at 10k remains **~59–62 ms median vs <50 ms** after
the four candidates are exhausted (1 rejected as 70× worse, 2 structural,
3 applied for ~3 ms, 4 noted). Final warm profile: walk+stat **27.7 ms**
(irreducible for non-git full-walk removal semantics) + FTS churn **~5.5 ms**
+ `Ref.file` delete-scan **~4 ms** + necessary creates/edges/resolution/
refresh/selection **~22 ms**. No target or test was weakened.

The remaining removable cost is the FTS delete+reinsert of ~10 UNCHANGED
symbols and the unindexed `Ref.file` delete-scan — both eliminated only by a
**diff-based `replace_file`** (keep unchanged symbols/refs/edges, touch only
the delta; estimated ~8–10 ms ⇒ ~50 ms, borderline). That restructures the
M1.1 per-file write contract and is beyond this sprint's sanctioned
candidates, so it is reported as the **M2 carryover**, not attempted here.

## Reproduce (perf attempt)

```
uv run python eval/b5/bench.py --size 10k --phase gen,cold --workdir /tmp/opencode/b5perf/base
uv run python /tmp/opencode/b5perf/probe_profile.py     # statement-level warm profile
uv run python /tmp/opencode/b5perf/probe_delete.py      # walk floor + FTS drop probe
uv run python /tmp/opencode/b5perf/probe_variants.py    # UNWIND / pkdel variants + PK-read costs
uv run python eval/b5/bench.py --size 1k  --workdir /tmp/opencode/b5perf/final-1k
uv run python eval/b5/bench.py --size 10k --phase gen,cold --workdir /tmp/opencode/b5perf/final-10k
uv run python eval/b5/bench.py --size 10k --phase incremental,queries --workdir /tmp/opencode/b5perf/final-10k
```

Raw results: `/tmp/opencode/b5perf/final-1k/results.json`,
`/tmp/opencode/b5perf/final-10k/results.json` (session tmp dirs). Probe
scripts live in `/tmp/opencode/b5perf/` (not committed).
