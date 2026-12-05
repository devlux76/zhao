# Concurrency baseline (issue #199): MCP tool calls over HTTP, N clients

Pre-fix BASELINE. Zhao v2 serializes MCP tool calls per repo; these runs record
throughput and latency as the number of concurrent HTTP clients N grows, so the
numbers can be compared after the fix.

Harness: `eval/b5/concurrency.py` (reuses `tests/core/concurrency_harness.py`; the
real server runs in-process over streamable HTTP, one fresh server and demo repo
per N, 64 `m{i}.demo` files). Latency is per tool call, measured client-side.
`stale_revision` is counted separately from `errors`.

## Machine and code

| item | value |
|---|---|
| CPU | Intel Xeon @ 2.30 GHz, 4 vCPU (`os.cpu_count()` = 4) |
| RAM | 15 GB |
| OS | Linux 6.18.44 (glibc 2.39), x86_64 |
| Python | 3.14.6 (`.venv`) |
| Git commit | `82002a7` (runs a, b) and `df810d5` (runs b2, c) |

The commit moved during the session because other agents committed tests for #199.
`git diff` shows no change under `src/` between `1d49d62` and `df810d5`, so the server
code is identical across all four runs. The per-run JSON records the commit it used.

## Runs

Raw numbers and environment: `eval/b5/concurrency-baseline-*.json`.

- (a) reads only: `--clients 1,4,16,64 --ops 800`
- (b) 10% writes: `--clients 1,4,16,64 --write-ratio 0.1` (ops left at default 400)
- (c) 10% writes, 0.5 s check: `--clients 1,4,16,64 --ops 200 --write-ratio 0.1 --check-delay 0.5`
- (b2) supplementary, not requested: as (b) with `--check-delay 0.01`. See the note on (b).

Each run took under 30 s.

### (a) Reads only, 800 ops

| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 800 | 5.149 | 155.4 | 6.05 | 9.19 | 12.4 | 0 | 0 |
| 4 | 800 | 4.61 | 173.6 | 22.61 | 31.52 | 37.43 | 0 | 0 |
| 16 | 800 | 4.919 | 162.6 | 96.69 | 119.85 | 190.99 | 0 | 0 |
| 64 | 800 | 5.346 | 149.6 | 406.99 | 591.81 | 627.04 | 0 | 0 |

### (b) 10% writes, real `check_repo`, 400 ops

| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 400 | 3.707 | 107.9 | 9.0 | 13.78 | 17.56 | 40 | 0 |
| 4 | 400 | 2.499 | 160.0 | 24.41 | 33.37 | 37.31 | 37 | 0 |
| 16 | 400 | 2.644 | 151.3 | 105.46 | 124.57 | 134.34 | 42 | 0 |
| 64 | 400 | 3.053 | 131.0 | 449.75 | 596.04 | 608.42 | 48 | 0 |

Every write is an error here (40 of 40 `replace_body` calls at N=1, and so on). The
demo pack has no container check, so `check=true` with the real `check_repo` returns
`check_failed` ("no container check for: m0.demo"). These numbers therefore measure the
fast failure path, not a commit, and are not a usable write baseline. Run (b2) gives one.

### (b2) Supplementary: 10% writes, 0.01 s stub check, 400 ops

| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 400 | 4.659 | 85.9 | 8.32 | 35.28 | 44.25 | 0 | 0 |
| 4 | 400 | 3.385 | 118.2 | 27.06 | 64.56 | 79.95 | 0 | 0 |
| 16 | 400 | 3.393 | 117.9 | 135.32 | 178.17 | 202.29 | 0 | 0 |
| 64 | 400 | 3.407 | 117.4 | 523.84 | 652.88 | 692.73 | 0 | 0 |

### (c) 10% writes, 0.5 s check stub, 200 ops

| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 200 | 13.016 | 15.4 | 8.03 | 523.96 | 531.75 | 0 | 0 |
| 4 | 200 | 8.87 | 22.5 | 31.42 | 563.22 | 1070.09 | 0 | 0 |
| 16 | 200 | 12.385 | 16.1 | 1141.22 | 1693.1 | 2184.82 | 0 | 0 |
| 64 | 200 | 12.175 | 16.4 | 3063.16 | 5082.73 | 5596.92 | 0 | 0 |

## Interpretation

- Reads (a) are flat at about 150 to 175 ops/s from N=1 to N=64. Adding clients adds no
  throughput, and p50 grows roughly linearly with N (6 ms to 407 ms, about 67x for 64x
  the clients). That is the signature of one serialized queue per repo.
- Writes with a stub check (b2, and c) show the same shape: throughput plateaus once
  N≥4 (about 118 ops/s in b2), and p50 scales with N.
- In (c) the 0.5 s check runs serially, so throughput stays at 15 to 22 ops/s and wall
  time tracks the roughly 20 checks times 0.5 s, about 10 s, regardless of N. A tool
  call that waits on a slow check blocks unrelated reads too, because they share the queue.
- After the fix, expect throughput to rise with N at least until the 4 vCPUs saturate,
  p50 to stay near the N=1 value for reads, and (c) to improve for reads while writes stay
  serialized per file.

## After phase 5 (unlock): reads on snapshots, one writer lock

Same machine (4 vCPU), same driver. Raw JSON: `concurrency-p5-*.json`. The classifier now
also reads the nested `error.code` that write tools return, so optimistic refusals count
as `stale_revision`, not errors. (Before the unlock, no write ever ran concurrently, so
none occurred.)

### (a) reads only, 400 ops

| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 400 | 2.797 | 143.0 | 6.54 | 9.4 | 10.98 | 0 | 0 |
| 4 | 400 | 2.241 | 178.5 | 21.83 | 29.04 | 32.33 | 0 | 0 |
| 16 | 400 | 2.086 | 191.8 | 81.02 | 111.72 | 129.69 | 0 | 0 |
| 64 | 400 | 2.271 | 176.1 | 359.65 | 442.99 | 453.94 | 0 | 0 |

### (b2) 10% writes, 0.01 s stub check, 400 ops

| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 400 | 3.63 | 110.2 | 6.37 | 30.57 | 38.96 | 0 | 0 |
| 4 | 400 | 2.308 | 173.3 | 14.77 | 86.7 | 123.54 | 0 | 1 |
| 16 | 400 | 2.685 | 149.0 | 48.0 | 523.99 | 770.17 | 0 | 5 |
| 64 | 400 | 2.412 | 165.8 | 236.8 | 1012.4 | 1388.17 | 0 | 6 |

### (c) 10% writes, 0.5 s check stub, 200 ops

| clients | ops | wall s | ops/s | p50 ms | p95 ms | p99 ms | errors | stale_revision |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 200 | 12.601 | 15.9 | 6.12 | 521.49 | 524.56 | 0 | 0 |
| 4 | 200 | 3.283 | 60.9 | 10.91 | 530.32 | 569.02 | 0 | 1 |
| 16 | 200 | 3.555 | 56.3 | 49.63 | 586.92 | 741.08 | 0 | 2 |
| 64 | 200 | 1.983 | 100.9 | 356.21 | 1126.26 | 1331.09 | 0 | 0 |

### What changed

- **Slow checks no longer stall the server (c).** Checks run outside the writer lock, so
  throughput rises with N (15 → 101 ops/s, 6×) and wall time drops from ~12 s to 2–3.5 s.
  p50 at N=16 falls from 1141 ms to 50 ms: reads no longer queue behind a check.
- **Cheap reads (a) are bound by something else.** Throughput rises only ~10–25% and p50
  still grows with N. The repo lock is gone, so the remaining queue is per-request Python
  work under the GIL (MCP/JSON handling and the harness's own clients share one process
  on 4 vCPUs). Ladybug queries release the GIL; protocol handling does not. A
  multi-process client run or free-threaded 3.14t would show the ceiling without the
  harness in the way.
- **Optimistic writes refuse instead of waiting.** The few `stale_revision`s in (b2)/(c)
  are two writers on the same file while a check ran: the later commit is refused (no
  lost update), as designed. Phase 6 transactions return the reason and let the agent retry.
