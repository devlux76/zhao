# HTTP Concurrency: Snapshot Reads, One Committer (#199)

Status: draft v1 · Scope: `dev/v2` at 9ce1111 · Replaces the per-repo
`store.lock` serialization in `mcp_server._run`.

## 0. Summary

The per-repo `RLock` exists to protect three unrelated things at once: the
single shared Ladybug `Connection`, a set of mutable Python caches on
`GraphStore`, and write atomicity. None of them needs a whole-repo lock:

| What the lock protects today | What should protect it instead |
|---|---|
| One shared `store.conn` used by every thread | A pool of read connections plus one writer connection. Ladybug already gives readers MVCC snapshots (§2). |
| Mutable warm caches (`_file_cache`, `_np_cache`, `_ref_cache`, `_defs_cache`, `_map_memo`, `_vcache`, …) | An immutable `Snapshot` per committed generation, swapped in by reference (§4.2) |
| Write atomicity and lost-update safety | The optimistic pipeline the design already has: revision pins, pre-image CAS, the journal. Add read-set validation for graph-dependent writes (§4.4). |

Recommendation: **Option B + C** below. Readers take no repo lock at all.
Writes plan, validate and run checks with no lock. They then go to a
per-repo **committer**: a single-writer actor that re-verifies, writes to
disk and the journal, reindexes in **one** Ladybug write transaction, and
publishes a new snapshot. Readers wait only if they touch a file that is
part of a commit in progress, and only until that commit finishes.

## 1. Why serialization was the wrong primitive

- The tool contract is already optimistic: reads return `revision`, writes
  pin it, stale pins get `stale_revision`, and `commit_plan` re-reads every
  pre-image before writing (`_verify_pre_images`, `_verify_write_target`).
  A global lock on top makes those checks almost unreachable for HTTP
  clients, while still costing all the latency.
- The lock covers work that is slow and needs no exclusion: the Docker check
  (`tx_commit.commit_plan` runs `checks.check_repo` inside `repo.store.lock`),
  diffing, syntax validation, and full `reindex`.
- The lock does not cover the boundary that does matter. Disk is not covered
  either way: an external editor or another process can change a file at
  any time, which is why reads already verify disk sha256 against the index.
- It is reentrant (`RLock`), so nested acquisition in `tx.py`, `rename.py`,
  `indexer.py`, `resolver.py` and `store.rows` hides which code actually
  needs exclusion. Every function grabs it "to be safe".

## 2. Measured engine facts (Ladybug 0.22.3, this repo's pin)

Probed with scratch scripts against the locked wheel. Not assumed from docs.

| Question | Result |
|---|---|
| Several `Connection`s on one `Database`, queried from several threads | Works. 8 parallel scans on 4 CPUs: 0.32 s wall vs 0.65 s serial, with a pure-Python spinner thread making progress throughout, so **the GIL is released during execution**. |
| Read on conn B while conn A has an open, uncommitted write tx | Returns immediately with the **pre-write value** (snapshot isolation). No blocking. |
| `BEGIN TRANSACTION READ ONLY` across several queries while another conn commits a write | All queries in the read tx see the **same snapshot**. The new value appears after the read tx ends. |
| Write on conn A while conn B holds an open read-only tx | Commits immediately (1 ms). `CHECKPOINT` succeeds afterwards. |
| Second writer while a write tx is open | **Refused immediately**: "Only one write transaction at a time is allowed". It does not queue. |
| One `Connection` shared by 4 threads | No error in the probe. We should not rely on this: there is no documented guarantee. |

Consequences: readers can be fully concurrent and snapshot-consistent today.
Writers must be serialized by us, because the engine refuses rather than
queues. Single-writer is the engine's model anyway (`docs/storage.md`).

## 3. Options

### A. Readers–writer lock around today's code

Swap the `RLock` for an RW lock: reads share it, writes take it exclusively.

- **+** Smallest diff. Satisfies the letter of "reads don't block reads".
- **−** One `store.conn` is still shared by all readers. Correctness then
  depends on undocumented engine thread safety (§2, last row).
- **−** Warm caches are still filled lazily by readers, so two readers can
  race on `store._np_cache = {...}`. On free-threaded 3.14t
  (`requires-python >= 3.14`) that becomes a real data race.
- **−** Writers still block every reader for the whole commit and reindex.
  A long `reindex` freezes the repo, and so does a commit under writer
  preference. Writer starvation needs a fairness policy.
- **−** Unlike MVCC, readers cannot see a consistent multi-query view
  without holding the lock across the whole tool call.

Verdict: a stopgap. It repeats the original mistake with a finer lock.

### B. MVCC snapshot reads + single committer (recommended core)

- A pool of read connections. Each read tool runs inside
  `BEGIN TRANSACTION READ ONLY … COMMIT` on a checked-out connection.
- One writer connection, owned by a per-repo committer.
- **+** Readers never block on writers or on each other. The engine
  guarantees each read sees one committed state.
- **+** Matches the engine's model. No reliance on experimental multi-writer.
- **−** Needs C (or an equivalent) for the Python caches, plus a defined
  disk/graph consistency rule (§4.3).

### C. Immutable per-generation `Snapshot` for warm caches (pairs with B)

Every derived in-memory map moves into a frozen `Snapshot(gen, …)`. The
committer builds the next one from the previous one plus the delta of
changed files, then publishes it with one reference assignment. Readers take
`repo.snapshot` once per call and never see a half-updated map.

- **+** No locks on the read path. Safe under free-threading.
- **+** `_files_gen` / `_map_memo_gen` invalidation turns into "new
  snapshot", which removes a class of stale-memo bugs.
- **−** Copy-on-write costs O(files) per commit for the dict copies. That is
  fine at 10⁴ files. If `eval/b5` shows it matters, move to persistent maps
  or per-file shards.

### D. Committer as an actor with a queue (implementation choice inside B)

Callers submit a `CommitJob` and `await` a future. One thread per repo owns
the writer connection and drains the queue in FIFO order.

- **+** A queued write holds no worker thread. That matters for the
  thread-pool ceiling (#199 item 4).
- **+** FIFO fairness, a natural place for backpressure (a queue cap gives a
  `busy` refusal), and room for group commit later: coalesce the reindex of
  several queued commits into one graph transaction.
- **−** Slightly more machinery than a mutex. Exceptions must cross a future.

Recommended over a plain mutex. The extra code is small, and it is what
makes "queued writers don't consume threads" true.

### E. Pessimistic per-file / per-symbol locks

- **−** Rename and batches span files, which needs lock ordering, deadlock
  avoidance and timeouts. It duplicates what CAS plus read-set validation
  already guarantee with no waiting. Rejected.

### F. Multi-process (one process per repo or per client)

- **−** Only one read-write `Database` per store path across processes. The
  server would become a router with cross-process snapshot coordination.
  This gives nothing that B doesn't give in-process. Rejected for now.
  Revisit only if the GIL becomes the bottleneck *after* B. The Python
  parts are the bottleneck, not Ladybug.

### G. Different store engine, or Ladybug concurrent writes

- **−** Ladybug multi-writer is refused by the engine (§2). Replacing the
  store is a quarter of work to obtain what MVCC already provides. Rejected.

**Pick: B + C, with D for the committer.** The rest of this document
specifies that design.

## 4. Design

### 4.1 Store layer (`store.py`)

```
GraphStore
  db: ladybug.Database
  writer: ladybug.Connection          # committer thread only
  readers: ReaderPool                 # N connections, LIFO checkout
  snapshot: Snapshot                  # published reference; never mutated
  publish_lock: threading.Lock        # held for microseconds (§4.2)
```

- `rows(store, …)` disappears from the read path. Use
  `with read_view(repo) as v: v.rows(q, params)` instead. `read_view`
  checks out a connection, runs `BEGIN TRANSACTION READ ONLY`, binds the
  matching `Snapshot`, and commits or returns the connection on exit.
- Write primitives (`replace_file`, `remove_file`, `set_resolved`,
  `_meta_set`) take an explicit `WriteTx` handle and **no longer
  BEGIN/COMMIT themselves**. The committer opens one transaction per commit
  job (§4.5).
- `close_store` drains the pool (waiting for checked-out connections, with a
  timeout), then closes the writer and the db.
- Set `set_max_threads_for_exec(1)` on reader connections by default: we
  get parallelism across requests, not within one. Make it configurable.

### 4.2 Snapshot and consistent publish

```
@dataclass(frozen=True)
class Snapshot:
    gen: int
    files: Mapping[str, FileMeta]        # was _file_cache + _meta_cache
    defs: Mapping[str, tuple[Def, ...]]  # was _defs_cache
    names: Mapping[str, tuple[int, ...]] # was _np_cache
    refs: Mapping[str, RefRows]          # was _ref_cache
    module_paths: Mapping[str, Mapping[str, frozenset[str]]]
    changed: tuple[CommitRecord, ...]    # ring buffer for §4.4
```

Pairing rule: the Ladybug read tx and the `Snapshot` must describe the same
commit.

- Committer: `with publish_lock: writer.execute("COMMIT"); store.snapshot = new`
- Reader: `with publish_lock: snap = store.snapshot; conn.execute("BEGIN TRANSACTION READ ONLY")`

Both critical sections are tiny: no queries, no I/O beyond the BEGIN and
COMMIT calls. Readers never wait behind reindexing, only behind the commit
instruction itself.

Resolver memos (`_map_memo`, `_vcache`) are per-generation. Keep them on the
snapshot as a lock-guarded compute-once memo (fill-only, keyed by
`(file, lang)`), or rebuild them in the committer. Readers may fill a memo
but never invalidate one.

### 4.3 Disk ↔ graph consistency for readers

Disk is outside every transaction. Today a reader verifies
`sha256(disk) == indexed sha` and refuses with `stale_revision` otherwise.
After this change, the window between "committer wrote bytes" and "committer
published the new snapshot" would produce spurious refusals.

Rule: the committer publishes an **in-flight set** of paths with a
completion `Event` before its first disk write, and clears it after publish.

- A reader whose verified read finds a digest mismatch checks the in-flight
  set. If the path is in flight, it waits on that commit's event (bounded,
  default 2 s), takes a fresh view, and retries **once**.
- Otherwise the mismatch is a real external change, and we keep today's
  behaviour (`stale_revision` + `graph_stale`).
- Opportunistic: `store.source_for_file(digest)` already serves bytes by
  content hash from the LRU source cache. A reader that finds the snapshot's
  digest in the cache uses those bytes and never touches disk. That gives a
  true snapshot read with no wait. Disk stays the fallback.

This is the "wait only if you would see partially committed state" clause
of #199, scoped to the paths a commit is writing.

### 4.4 Write pipeline: plan outside, commit inside

| Phase | Where | Work |
|---|---|---|
| P1 Plan | caller thread, read view | resolve target in snapshot, read disk, splice, build `PlannedWrite`s, **record read set** |
| P2 Validate | caller thread | syntax validation, diff, `bytes_changed`, extraction for written files (warms `extract_cached` by digest) |
| P3 Check | check limiter | container check on the overlay. No repo lock. |
| — | — | `apply=false` returns here and never enters the committer |
| P4 Commit | committer | validate (CAS + read set) → journal pending → atomic writes → journal commit → one graph tx → publish |

**Read-set validation** (optimistic concurrency control). Pre-image CAS
catches changes to files *we write*. It does not catch changes to files we
only *read* to decide the plan:

- `rename`: another agent adds a caller of the old name in file X after we
  planned. Our rename misses X → broken reference. Or someone introduces the
  new name → a collision we didn't see.
- `delete` with `force=false`: another agent adds a caller after our
  live-caller check passed.

Every commit appends a `CommitRecord(gen, paths, names)` to the snapshot
ring. `names` is the set of symbol and ref leaf names added, removed or
re-pointed in the written files (old ∪ new extraction). Each plan carries
`ReadSet(gen, paths, names)`:

| Tool | read-set names |
|---|---|
| `replace_body`, `insert_adjacent`, `text_edit`, `create_file` | none (paths only: today's CAS) |
| `delete` (no force) | target leaf name |
| `rename` | old leaf name, new leaf name |
| `apply_batch` | union of its edits |

At commit: if any record with `gen > plan.gen` intersects the read set, or
the ring no longer reaches back to `plan.gen`, refuse with `stale_revision`
and `reason: "read_set_changed"` (plus `conflicting_paths`). This needs no
new error code and keeps the retry advice the same. Optional later: the
committer re-plans `rename` once automatically before refusing.

### 4.5 Committer (per repo)

- One thread per active repo; owns `store.writer` and the journal handle.
- `submit(job) -> Future`. Tools `await asyncio.wrap_future(...)`.
- Commit job, in order:
  1. Read-set validation (§4.4), then `_verify_pre_images` (unchanged).
  2. `pending_rows_for_paths` gate (unchanged).
  3. Publish the in-flight set for `paths`.
  4. Journal `record_batch(committed=False)` → atomic writes with per-write
     CAS → `commit_batch` (unchanged logic, moved from `commit_plan`).
  5. `BEGIN TRANSACTION` on writer → `index_paths` body (reuses
     extractions from P2 when digests match) → `refresh_resolution` /
     `repair_imports` / reverse-importer refresh → build the next
     `Snapshot` from the delta → `with publish_lock: COMMIT; swap`.
  6. Clear the in-flight set and set the event.
- **Fix found in this review:** `index_paths` currently calls
  `replace_file`, and each call BEGINs and COMMITs its own Ladybug
  transaction. With concurrent readers, a multi-file batch would become
  visible file by file. Step 5 makes the whole batch one graph transaction.
  This is required for "all-or-nothing", not optional.
- Failures keep today's envelopes (`rollback_failed`,
  `journal_commit_failed`, `reindex_failed`). On a failed graph tx: ROLLBACK,
  keep the old snapshot published, and mark the paths stale so the next
  `status` reports them. The bytes are on disk and journaled, as today.
- `undo` becomes a committer job too: it writes files and reindexes.
- `reindex` (full): disk walk, hashing and parsing run outside the
  committer. Only the graph apply runs inside. Readers continue on the old
  snapshot throughout. Activation and journal recovery run before the repo
  is published to `_shared`, so they stay single-threaded.
- Backpressure: queue cap `ZHAO_MAX_QUEUED_COMMITS` (default 256). Beyond
  it, refuse with a new retryable `busy` code (doc it in
  `tool-surface.md`).
- Later, only if `eval/b5` asks for it: group commit. Drain up to K queued
  jobs whose path sets are disjoint, run steps 1–4 per job, then step 5 once
  for the union. Each job still gets its own `batch_id` and journal batch.

### 4.6 Dispatch and limits (`mcp_server.py`)

Tools become `async def` so the SDK no longer calls
`anyio.to_thread.run_sync` with its implicit 40-token limiter. We offload
explicitly:

| Limiter | Env / flag | Default | Guards |
|---|---|---|---|
| reads | `ZHAO_READ_CONCURRENCY` / `--read-concurrency` | `min(32, 4 × cpu)` | read tools; also the reader-pool size |
| planners | `ZHAO_WRITE_CONCURRENCY` | `min(16, 2 × cpu)` | P1–P2 of writes |
| checks | `ZHAO_CHECK_CONCURRENCY` | `2` | P3 container checks (Docker) |
| commit queue | `ZHAO_MAX_QUEUED_COMMITS` | `256` | committer backlog → `busy` |

Use `anyio.CapacityLimiter` + `anyio.to_thread.run_sync(fn, limiter=…)`.
Waiting for the committer is an `await`, so it holds no thread. Expose
current limiter occupancy and committer queue depth in `status`.

### 4.7 Thread-safety audit (#199 item 5)

| Item | Today | Action |
|---|---|---|
| `store.conn` | shared by all | split writer / reader pool (§4.1) |
| `GraphStore._*_cache`, `_files_gen`, `_map_memo*`, `_module_paths`, `_vcache` | mutable, lazily filled by readers | move to `Snapshot` (§4.2); delete the fields |
| `needs_resolve_langs`, pack stamps (`sync_pack_stamps`) | mutated from `index_paths` on every write | committer-only; read path consults the snapshot |
| `store._SOURCE/_TREE/_EXTRACT/_ANALYSIS_CACHE` | guarded by `_CACHE_LOCK`; computed outside it | OK. Duplicate computation under a race is benign. |
| tree-sitter `Tree` objects shared from `_TREE_CACHE` to readers | shared across threads | **verify.** py-tree-sitter documents trees as not thread-safe for concurrent use. Either hand out `tree.copy()` or cache only `Extraction`/`Analysis` (plain data) and reparse per call (parsers are already `ThreadLocalParser`). |
| `sdk.ThreadLocalParser` | per-thread | OK |
| `plugins.registry()` lazy global | check-then-set | guard with a lock, or initialise eagerly at server start |
| `mcp_session._shared` | read without `_LOCK` in `get_active` | take `_LOCK` for lookups, or store an immutable mapping swapped under `_LOCK`. Needed for free-threaded builds. |
| repo close during in-flight calls | refcount only covers connections | in-flight counter per repo; `_release` at zero refs waits for drain before `close_store` |
| journal (SQLite, per-op connection, `busy_timeout`) | fine | committer is the only writer; `peek_*` reads stay concurrent |

Add a CI job on CPython 3.14t (free-threaded) running the concurrency suite.
That is where hidden dict races surface.

## 5. Phased delivery

Every phase merges green and is shippable on its own.

1. **Harness first (red tests).** Add `tests/core/test_http_concurrency.py`
   with the #199 acceptance tests below. Use a stub check pack with a
   sleeping check and an instrumented interval recorder. Add the
   `eval/b5/concurrency` driver (N = 1, 4, 16, 64; throughput, p50, p95).
   Record today's baseline numbers.
2. **Store split.** Reader pool + `read_view`, writer connection, write
   primitives take a `WriteTx`, and `index_paths` runs in one graph tx.
   Still under the old lock. No behaviour change except batch atomicity.
3. **Snapshot.** Move every warm cache into `Snapshot` and build it
   incrementally in the indexer. Delete the `GraphStore` cache fields.
   Still under the old lock.
4. **Committer + read-set validation.** Move P4 into the committer and add
   the in-flight set and the disk/graph retry rule. `commit_plan` splits into
   `prepare_plan` (P1–P3) and `CommitJob`.
5. **Unlock.** Async tools, limiters, delete `ms.repo_lock` and every
   `with store.lock`. Delete `GraphStore.lock`. The architecture gate test
   asserts `store.lock` no longer exists, so it can't creep back.
6. **Docs.** `architecture.md` §4, `storage.md` concurrency bullet,
   `tool-surface.md` (`busy`, `read_set_changed`, limiter knobs), and the
   `mcp_session.py` docstring.
7. **Optional:** group commit and automatic `rename` re-plan, only if
   `eval/b5` at N = 64 shows the committer saturated.

## 6. Acceptance tests (from #199, made concrete)

- **Overlapping reads.** 16 clients × `outline`/`where`/`uses` on one repo.
  Assert every pair of recorded intervals overlaps with at least one other
  read, and wall time < 3 × single-call p50.
- **Slow check doesn't block.** Client A: `replace_body(check=true)` with a
  2 s stub check. During it, client B's reads finish in < 200 ms, and B's
  `apply` to another file commits before A's check returns.
- **Same-symbol race.** Two clients plan `replace_body` on one symbol from
  the same revision and apply together. Exactly one gets `applied: true`;
  the other gets `stale_revision`. The file bytes equal the winner's
  post-image. The journal holds one committed batch.
- **Rename vs new caller.** A plans `rename foo→bar`. B adds a call to
  `foo` in another file and commits. A applies and gets `stale_revision`
  with `reason: read_set_changed`. Re-plan and apply succeeds, with zero
  unresolved refs to `foo`.
- **Batch visibility.** A reader polling during a 2-file `apply_batch`
  never sees file 1 reindexed while file 2 is not (instrument via snapshot
  gen + graph queries).
- **Swarm stress.** M = 16 clients × K = 200 mixed tasks (70 % reads, 25 %
  single edits, 5 % rename/batch) on one repo, seeded. Afterwards: zero
  fidelity violations (every non-target byte identical), no lost writes
  (every `applied` batch's post-image is reachable by replaying journal
  order), `undo` in reverse order restores the seed byte for byte, and
  `index_repo` from scratch produces a graph equal to the live one
  (integrity check).
- **Limits.** With `ZHAO_READ_CONCURRENCY=4`, 64 concurrent reads never
  have more than 4 in flight (measured), and all complete.
- **Free-threaded.** The suite above passes on 3.14t.

## 7. Risks and open questions

- **Tree thread safety** (§4.7) is the main unknown on the read path.
  Resolve it in phase 3 with a stress test before relying on it.
- **Snapshot copy cost** at large repos. Measure in phase 3. Switch to
  sharded or persistent maps only if needed.
- **Reader-pool sizing vs Ladybug memory**: each connection has its own
  buffers. Measure RSS at 32 readers.
- **Read-set precision.** Leaf-name tracking is conservative: it may refuse
  a rename that would have been safe. That is the right direction to err.
  Track the false-refusal rate in the stress run.
- **Cross-process writers** (the stdio CLI against the same store while the
  HTTP server runs) are unchanged: still excluded by Ladybug's process lock
  and reported as `store_locked`. Out of scope here.
