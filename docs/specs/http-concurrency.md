# HTTP Concurrency: Optimistic Transactions over Snapshot Reads (#199)

Status: draft v2 · Scope: `dev/v2` at 9ce1111 · Replaces the per-repo
`store.lock` serialization in `mcp_server._run`.

## 0. Summary

Agents work in **optimistic transactions**. `begin_transaction` takes no
lock. It only tells the server "someone is about to write". The agent then
stages edits that nobody else sees, and `commit_transaction` validates the
transaction **as a whole**: base revisions, everything the edits depended
on, syntax, and an optional container check on the final state. Only then
does anything reach disk. If validation fails, the agent gets a structured
reason and can retry, or ask the server to replay its edits on the new
state (`rebase`).

Underneath:

- **Reads take no repo lock.** Each read runs in a Ladybug read-only
  snapshot paired with an immutable `Snapshot` of the in-memory caches. File
  bytes come from a version-retaining blob layer, so a read never waits on
  a writer (§5).
- **One committer per repo** serializes only the commit itself: verify,
  journal, write, reindex in one graph transaction, publish. The engine
  allows only one writer (§2), and the commit step is short.
- Today's one-shot tools (`replace_body(apply=true)`, `apply_batch`, …)
  stay. They become auto-commit transactions on the same pipeline, so
  nothing breaks.

This is the Postgres model (§4), adapted to two facts: files on disk are
outside any MVCC, and agent transactions can run for minutes.

## 1. Why serialization was the wrong primitive

The per-repo `RLock` protects three different things at once:

| What it protects | What should protect it |
|---|---|
| One `store.conn` shared by every thread | A reader-connection pool and one writer connection. Ladybug gives readers MVCC snapshots (§2). |
| Mutable warm caches on `GraphStore` (`_file_cache`, `_np_cache`, `_ref_cache`, `_defs_cache`, `_map_memo`, `_vcache`, …) | An immutable `Snapshot` per committed generation, swapped in by reference (§5.2) |
| Write atomicity and lost updates | Optimistic validation at commit, which the design already half has: revision pins, pre-image CAS (`_verify_pre_images`), the journal |

The lock also covers slow work that needs no exclusion: the Docker check
runs inside `repo.store.lock` in `tx_commit.commit_plan`, as do diffing,
validation and full `reindex`. Yet it does not cover the boundary that
matters: external edits to disk. That is why reads already compare disk
sha256 with the index. Because the lock is reentrant, every module grabs it
"to be safe", which hides which code needs exclusion at all.

## 2. Measured engine facts (Ladybug 0.22.3, this repo's pin)

Probed against the locked wheel with scratch scripts, not taken from docs.

| Question | Result |
|---|---|
| Several `Connection`s on one `Database`, queried from several threads | Works. 8 parallel scans on 4 CPUs: 0.32 s wall vs 0.65 s serial, with a pure-Python thread making progress throughout: **the GIL is released**. |
| Read on conn B while conn A has an open, uncommitted write tx | Returns immediately with the **pre-write value**. |
| `BEGIN TRANSACTION READ ONLY` over several queries while another conn commits | Every query sees the **same snapshot**. |
| Write while another conn holds a read-only tx | Commits immediately. `CHECKPOINT` succeeds afterwards. |
| Second writer while a write tx is open | **Refused immediately**: "Only one write transaction at a time". It does not queue. |
| One `Connection` shared by 4 threads | No error in the probe. Not relied on: there is no documented guarantee. |

## 3. Options considered

| Option | Verdict |
|---|---|
| A. Readers–writer lock around today's code | Stopgap. One shared connection and racy lazy caches remain, and writers still freeze every reader during commit and reindex. |
| B. MVCC snapshot reads + single committer | **Adopted** as the engine layer (§5). |
| C. Immutable per-generation cache `Snapshot` | **Adopted**, paired with B. |
| D. Committer as an actor with a queue | **Adopted**. A queued commit holds no worker thread; it also gives FIFO fairness and backpressure. |
| E. Pessimistic per-file / per-symbol locks | Rejected. Cross-file rename and batches need lock ordering and deadlock handling, and agents can hold transactions for minutes. |
| F. Multi-process server | Rejected. Only one read-write `Database` per store across processes. |
| G. Other engine, or Ladybug multi-writer | Rejected. The engine refuses a second writer, and MVCC already gives us what we need. |
| **H. Client-visible optimistic transactions** | **Adopted as the write surface** (§6). |

## 4. Prior art: Postgres

| Postgres | Zhao |
|---|---|
| MVCC row versions (`xmin`/`xmax`), per-statement or per-transaction snapshot; readers and writers never block each other | Ladybug MVCC for the graph; a `Snapshot` for caches; retained blob versions for file bytes (§5.3) |
| Snapshot taken under `ProcArrayLock` shared; commit clears the xid under it exclusive, so no half-committed view | `publish_lock`: reader pairs snapshot + `BEGIN READ ONLY`; committer pairs `COMMIT` + snapshot swap (§5.2) |
| REPEATABLE READ: concurrent update of the same row → "could not serialize access", client retries | Write conflict at commit → `conflicts[].kind = "write"`, agent retries or rebases |
| SERIALIZABLE (SSI): SIREAD locks track reads, aborting write skew | `isolation: "serializable"` tracks every read in the transaction; the default tracks the read sets that edits imply (§6.3) |
| SSI lock escalation (tuple → page → relation) gives false aborts and is accepted | Name-level read tracking is coarse in the same safe direction |
| Dead tuples kept until no snapshot can see them; `VACUUM` uses the xmin horizon | Retired file versions kept until no live read snapshot is older (§5.3) |
| WAL insert is the only serial step; group commit | One committer; group commit is optional (§7) |
| `max_connections` + a pooler | Explicit limiters + reader pool (§5.6) |

**Where we deliberately differ.**

1. **Single writer.** Ladybug forces it. Planning, validation and checks
   run outside it, so the serial part stays short.
2. **Long transactions don't hold back cleanup.** A Postgres transaction
   left open for an hour pins the vacuum horizon. A Zhao transaction holds
   no engine transaction and no snapshot. It records base revisions (sha256)
   and its own staged bytes, and is validated at commit. An idle agent
   costs only its own staging space.
3. **Operations, not just bytes.** The transaction keeps an **op log**
   (`replace_body Mod/f`, `rename A→B`, …), so after a conflict the server
   can replay the agent's intent on the new state (§6.5). Postgres can't do
   that, because it only sees row writes.

## 5. Engine layer

### 5.1 Store (`store.py`)

```
GraphStore
  db: ladybug.Database
  writer: ladybug.Connection          # committer thread only
  readers: ReaderPool                 # N connections, LIFO checkout
  snapshot: Snapshot                  # published reference; never mutated
  publish_lock: threading.Lock        # held for microseconds
  versions: VersionStore              # §5.3
```

- The read path uses `with read_view(repo) as v: v.rows(q, params)`, which
  checks out a connection, runs `BEGIN TRANSACTION READ ONLY`, binds the
  matching `Snapshot`, then commits and returns the connection.
- Write primitives (`replace_file`, `remove_file`, `set_resolved`,
  `_meta_set`) take a `WriteTx` handle and **no longer BEGIN/COMMIT
  themselves**.
- Reader connections default to `set_max_threads_for_exec(1)`: parallelism
  comes from running requests side by side, not from one query using many
  threads.

### 5.2 Snapshot and consistent publish

```
@dataclass(frozen=True)
class Snapshot:
    gen: int
    files: Mapping[str, FileMeta]          # was _file_cache + _meta_cache
    defs: Mapping[str, tuple[Def, ...]]    # was _defs_cache
    names: Mapping[str, tuple[int, ...]]   # was _np_cache
    refs: Mapping[str, RefRows]            # was _ref_cache
    module_paths: Mapping[str, Mapping[str, frozenset[str]]]
    history: tuple[CommitRecord, ...]      # ring buffer for read-set validation
```

- Committer: `with publish_lock: writer.execute("COMMIT"); store.snapshot = new`
- Reader: `with publish_lock: snap = store.snapshot; conn.execute("BEGIN TRANSACTION READ ONLY")`

The committer builds the next snapshot from the previous one plus the
delta. That is O(files) of dict copying per commit, which is fine at 10⁴
files; switch to sharded or persistent maps only if `eval/b5` says so.
Resolver memos become fill-only memos per generation.

### 5.3 File bytes: retained versions instead of waiting

Disk is outside every transaction. Without care, a reader between "the
committer overwrote the file" and "the new snapshot is published" would see
new bytes against an old graph. That gives a spurious `stale_revision`, or
forces readers to wait.

Fix, the same way Postgres keeps dead tuples:

- `VersionStore`: `{sha256: bytes}` for **retired** versions. Before the
  committer overwrites or deletes a file, it puts the pre-image in the store
  tagged with `retired_at_gen`. The journal already has those bytes, so no
  new durability is needed.
- A reader wants the bytes for `snap.files[path].sha256`. If the disk digest
  matches, it uses disk. Otherwise, if `versions` has that digest, it uses
  those bytes. Otherwise the file was changed outside Zhao, and today's
  `stale_revision` + `graph_stale` applies.
- Cleanup: readers register their snapshot `gen` for the duration of the
  call (milliseconds). A retired version is dropped once
  `retired_at_gen <= min(active reader gens)`. That is the horizon rule.
  Transactions do not register (§4, difference 2).

There is no in-flight set and no reader waiting: every read is
snapshot-consistent and never blocks.

### 5.4 Committer (per repo, actor)

One thread per active repo owns `store.writer`. Callers `submit(job) ->
Future`, and async tools `await` it. A commit job:

1. **Validate** (§6.4): write conflicts, read-set conflicts,
   `recovery_required` gate. Refuse fast. No disk I/O beyond hashing.
2. Retain pre-images in `versions` (§5.3).
3. Journal `record_batch(committed=False)` → atomic writes with per-write
   CAS → `commit_batch`. This is today's logic, moved from `commit_plan`.
4. `BEGIN TRANSACTION` on the writer → incremental reindex of the written
   paths (reusing extractions computed during staging) → resolution
   refresh, `repair_imports`, reverse importers → build the next `Snapshot`
   → `with publish_lock: COMMIT; swap`.

**Required fix:** `index_paths` today calls `replace_file`, which commits
its own transaction per file. With concurrent readers, a multi-file commit
would become visible file by file. Step 4 makes the whole commit one graph
transaction.

Failures keep today's envelopes (`rollback_failed`,
`journal_commit_failed`, `reindex_failed`). If the graph tx fails, roll it
back, keep the old snapshot, and mark the paths stale. Bytes are on disk
and journaled, as today. `undo` and full `reindex` also run as committer
jobs. For `reindex`, the walk, hashing and parsing happen outside; only the
graph apply happens inside. Queue cap `ZHAO_MAX_QUEUED_COMMITS` (default
256), with a retryable `busy` refusal beyond it.

### 5.5 Thread-safety audit (#199 item 5)

| Item | Today | Action |
|---|---|---|
| `store.conn` | shared by all | writer + reader pool |
| `GraphStore._*_cache`, `_files_gen`, `_map_memo*`, `_module_paths`, `_vcache` | mutable, lazily filled by readers | move into `Snapshot`; delete the fields |
| `needs_resolve_langs`, pack stamps | mutated on every write | committer-only |
| `store._SOURCE/_TREE/_EXTRACT/_ANALYSIS_CACHE` | under `_CACHE_LOCK` | OK. Duplicate computation under a race is benign. |
| tree-sitter `Tree` objects shared from `_TREE_CACHE` | shared across threads | **Verify.** Hand out `tree.copy()`, or cache only `Extraction`/`Analysis` and reparse per thread (parsers are already `ThreadLocalParser`). |
| `plugins.registry()` lazy global | check-then-set | initialise eagerly at start, or guard it |
| `mcp_session._shared` | read without `_LOCK` | lock it, or swap an immutable mapping |
| repo close during in-flight calls | refcount covers connections only | in-flight counter; close drains first |
| journal (SQLite, per-op connection) | fine | the committer is the only writer |

CI runs the concurrency suite on free-threaded CPython 3.14t, where hidden
dict races show up.

### 5.6 Dispatch and limits

Tools become `async def`, which bypasses the SDK's implicit 40-token
`anyio.to_thread` limiter. We offload explicitly through named
`anyio.CapacityLimiter`s:

| Limiter | Env | Default | Guards |
|---|---|---|---|
| reads | `ZHAO_READ_CONCURRENCY` | `min(32, 4 × cpu)` | read tools; also the reader-pool size |
| staging | `ZHAO_WRITE_CONCURRENCY` | `min(16, 2 × cpu)` | planning and validating edits |
| checks | `ZHAO_CHECK_CONCURRENCY` | `2` | container checks (Docker) |
| commit queue | `ZHAO_MAX_QUEUED_COMMITS` | `256` | committer backlog → `busy` |
| open transactions | `ZHAO_MAX_OPEN_TX` | `256` per repo | `begin_transaction` → `busy` |

`status` reports limiter occupancy, queue depth and open transactions.

## 6. Transactions (write surface)

### 6.1 Lifecycle

```
begin_transaction(root?, isolation="snapshot"|"serializable", label?)
    -> {tx, base_gen, expires_at, contention: [...]}

replace_body(..., tx=T) / insert_adjacent / delete / text_edit /
create_file / rename / apply_batch            # stage; nothing touches disk
    -> {staged: true, op_index, diff, validation, revision: <staged sha>}

outline / inspect / diagnostics / where / uses / impact / search (..., tx=T)
    -> read-your-writes view (§6.2)

transaction_status(tx)          # staged ops, combined diff, dry-run validation
    -> {ops, diff, validation, would_commit: bool, conflicts: [...]}

commit_transaction(tx, check=false, rebase=false)
    -> {applied: true, batch_id, new_revisions, ...}
     | {applied: false, conflicts: [...], rebaseable: bool, tx_state: "open"}

abort_transaction(tx)
```

- **`begin_transaction` takes no lock.** It records the intent (who, base
  generation, and later the paths touched) and returns a `tx` token
  (unguessable, 128-bit). The intent registry feeds `contention`: a
  heads-up such as "tx X (label 'refactor auth') is also staging
  `pkg/auth.py`". This is advisory only. It never blocks, and it helps
  agents pick their own work so they avoid conflicts in the first place.
- **Staging** plans each op against the transaction's current view
  (committed state + earlier staged ops in this tx). Ops compose in order,
  so two `replace_body` calls on one file see each other. The op is
  validated right away (syntax, target resolution), so an agent learns
  about a bad edit at once, not at commit. A file is **pinned at first
  touch**: its committed sha256 then becomes the base revision for that
  path.
- **Commit** sends the whole transaction through §6.4 and §5.4. One commit
  is one journal `batch_id`, so `undo(batch_id)` reverts the whole
  transaction.
- **A failed commit leaves the transaction open** (`tx_state: "open"`) with
  its conflicts. The agent can inspect, re-stage, `rebase`, or abort.
- **Expiry:** idle TTL `ZHAO_TX_IDLE_TTL` (default 30 min) and a staging cap
  `ZHAO_TX_MAX_BYTES` (default 64 MiB). An expired tx is refused with
  `tx_expired` and its staged diff is returned, so no work is silently lost.

### 6.2 What reads inside a transaction see

| Read | In-tx behaviour |
|---|---|
| `outline`, `inspect`, `diagnostics` on a staged file | staged bytes, re-extracted in memory (`extract_cached` by digest); `revision` = staged sha |
| `where`, `search` | committed graph, with symbols of staged files replaced by their in-memory extraction |
| `uses`, `impact` | committed graph + staged files' refs matched by name. v1 marks staged-file hits `overlay: true, resolved: false` until overlay resolution exists. |
| any file not staged | latest committed snapshot (per call) |

Each read call is internally consistent. A transaction is **not** pinned to
one snapshot for its whole lifetime (§4, difference 2). Anything it relied
on is checked at commit instead.

### 6.3 Isolation levels

| Level | Validated at commit | Analogue |
|---|---|---|
| `snapshot` (default) | **write set:** every staged path's base revision is still current. **Implied read sets of ops:** `rename` → old and new leaf names; `delete(force=false)` → the deleted name; cross-file delete-caller check over the final staged state. | Postgres REPEATABLE READ + targeted predicate checks |
| `serializable` | everything in `snapshot`, plus **every read** the tx made: paths read (`outline`/`inspect`/`diagnostics`) and names queried (`where`/`uses`/`impact`/`search`) | Postgres SERIALIZABLE (SSI) |

The default catches the write skew that matters in practice: a rename
racing a newly added caller, and a delete racing a new user. It doesn't
punish agents for everything they browsed. `serializable` is for agents
whose edit logic depends on what they read elsewhere.

Each commit appends `CommitRecord(gen, batch_id, tx_label, paths, names)`
to `Snapshot.history`. `names` holds the symbol and ref leaf names added,
removed or re-pointed in written files (old ∪ new extraction). Validation
intersects the read set with every record whose `gen > tx.base_gen` for
that item. If the ring no longer reaches back far enough, validation is
conservative: it falls back to a revision check for paths and reports
`kind: "history_truncated"` for names.

### 6.4 Commit validation and failure reasons

Validation order (cheap first): expiry → pending-journal gate → write set →
read set → whole-tx semantic checks (syntax per final file, cross-file
delete-caller check) → optional container check on the final overlay →
committer (§5.4), which re-runs the write-set and read-set checks against
the then-current generation before writing.

The container check runs **once, on the final state of the whole
transaction**, not per edit, and outside the committer.

Failure envelope:

```json
{
  "ok": false, "applied": false, "tx": "t_…", "tx_state": "open",
  "error": {"code": "tx_conflict", "message": "2 conflicts; rebase may resolve 1"},
  "conflicts": [
    {"kind": "write", "path": "pkg/a.py",
     "base_revision": "…", "current_revision": "…",
     "by": {"batch_id": "…", "tx_label": "add retries"},
     "ops": [0, 3]},
    {"kind": "read", "name": "fetch_user",
     "by": {"batch_id": "…"}, "reason": "new caller in pkg/b.py",
     "ops": [5]}
  ],
  "rebaseable": true,
  "rebase_preview": {"replayed": [0, 3], "failed": [{"op": 5, "code": "has_callers"}]}
}
```

| `kind` / code | Meaning | Agent's move |
|---|---|---|
| `write` | a staged path changed since first touch | `rebase`, or re-read and re-stage |
| `read` | something the tx depended on changed | re-read, re-check intent, rebase or re-stage |
| `history_truncated` | too many commits since base to prove safety | rebase |
| `syntax_rejected` | the final staged state doesn't parse | fix the op |
| `check_failed` | container check failed on final state | fix; `check` payload attached |
| `has_callers` | final state still references a deleted name | fix or `force` |
| `recovery_required` | an unresolved pending journal batch blocks a path | wait or retry |
| `tx_expired` | idle too long | begin again; staged diff returned |
| `busy` | commit queue full | back off and retry |

Every conflict names **which ops** it affects and **who** caused it, so the
agent can redo just those ops.

### 6.5 Rebase: replay intent on the new state

`commit_transaction(tx, rebase=true)`, or the preview inside a failed
commit, replays the op log on the current committed state:

- Structural ops address symbols by `name_path`, not bytes. A
  `replace_body Mod/f` that conflicted only because someone else edited
  `Mod/g` in the same file replays cleanly. This is the common swarm case,
  and plain byte-CAS refuses it.
- An op replays cleanly only if its target still resolves **and** the
  symbol it touches is unchanged since base. A body edited by both sides is
  a real conflict and stays a failure.
- If every op replays and no `read` conflicts remain, rebase moves
  `base_gen` forward and commits. Otherwise nothing is committed: the
  failing ops are reported and the transaction stays open.
- Rebase is never implicit. The agent asks for it, after seeing
  `rebaseable` and the preview.

### 6.6 Persistence and transports

Transaction state lives in `<store>.tx.db` (SQLite, alongside the journal):
the op log, base revisions, staged blobs, the read set and the intent.

- **stdio**, one process per call: the next process finds the tx by token.
- **Server restart:** open transactions survive. Expired ones are swept on
  activation.
- A tx is bound to the repo, not the connection: an agent that reconnects
  keeps its transaction. Possession of the token is the capability.

### 6.7 Compatibility

- A write tool **without** `tx`: `apply=false` stages into a throwaway tx
  and returns its status, which is today's preview. `apply=true` runs
  begin, the op and commit internally, which is today's apply.
  `stale_revision` stays the code for single-op write conflicts, so
  existing clients see no change.
- `apply_batch` without `tx` stays a one-shot transaction. Its edits keep
  today's "all planned against the same base" semantics. Inside a tx,
  edits compose in order.
- The surface goes from 19 to 23 tools (`begin_transaction`,
  `transaction_status`, `commit_transaction`, `abort_transaction`). Bump
  `SURFACE`.

## 7. Phased delivery

Every phase merges green and is shippable on its own.

1. **Harness (red tests).** `tests/core/test_http_concurrency.py`, a stub
   sleeping check pack, interval recorders, and the `eval/b5/concurrency`
   driver (N = 1, 4, 16, 64; throughput, p50, p95). Record the baseline.
2. **Store split.** Reader pool, `read_view`, writer connection, `WriteTx`,
   and one graph tx per commit. Still under the old lock.
3. **Snapshot + VersionStore.** Caches move into `Snapshot`; retired
   versions and the reader horizon. Still under the old lock.
4. **Committer + commit pipeline.** `commit_plan` splits into staging and
   `CommitJob`, with `CommitRecord` history and write- and read-set
   validation.
5. **Unlock.** Async tools, limiters. Delete `ms.repo_lock`, every
   `with store.lock`, and `GraphStore.lock`. The architecture gate asserts
   `store.lock` is gone.
6. **Transactions.** `tx.db`, the four new tools, the `tx` parameter on
   write and read tools, the overlay read view, isolation levels, the
   failure envelope, rebase, expiry, and the contention registry.
7. **Docs.** `architecture.md` §4, `storage.md`, `tool-surface.md` (new
   tools, codes `tx_conflict`/`tx_expired`/`busy`, knobs), and the
   `mcp_session.py` docstring.
8. **Optional:** group commit and overlay-accurate `uses`/`impact`, only if
   `eval/b5` or agent traces show the need.

## 8. Acceptance tests

From #199:

- **Overlapping reads:** 16 clients × reads on one repo. Every interval
  overlaps another; wall time < 3 × single-call p50.
- **Slow check doesn't block:** A commits with a 2 s stub check. B's reads
  finish in < 200 ms, and B's commit to another file lands before A's check
  returns.
- **Same-symbol race:** two transactions edit one symbol from the same
  base. Exactly one commits; the other gets `conflicts[].kind == "write"`,
  is not `rebaseable` for that op, and loses no bytes. The journal holds one
  batch.
- **Swarm stress:** M = 16 clients × K = 200 seeded mixed tasks. Zero
  fidelity violations and no lost writes. Undoing in reverse batch order
  restores the seed byte for byte. A from-scratch `index_repo` equals the
  live graph.
- **Limits:** `ZHAO_READ_CONCURRENCY=4` → never more than 4 reads in
  flight, and all complete.
- **Throughput:** `eval/b5` records throughput and p50/p95 for N = 1, 4,
  16, 64.

Transactions:

- **Isolation:** staged edits are invisible to other clients' reads until
  commit, and visible to the same tx's reads (read-your-writes).
- **No lock on begin:** 64 open transactions on one file; a non-tx write
  to that file commits immediately.
- **Disjoint commits:** two transactions on different files both commit,
  in either order.
- **Same file, different symbols:** A edits `Mod/f`, B edits `Mod/g`. B's
  plain commit reports `write`, `rebaseable: true`; `rebase=true` commits.
  Final file contains both edits.
- **Write skew:** A plans `rename foo→bar`; B adds a caller of `foo` and
  commits; A's commit reports `kind: "read"` naming `foo` and B's batch.
- **Serializable:** a tx that `inspect`ed file X and then edited Y fails
  `read` after X changes under `serializable`, and succeeds under
  `snapshot`.
- **Whole-tx semantics:** a tx whose op 2 makes the file unparsable and
  whose op 3 fixes it commits; the container check runs once.
- **Batch visibility:** during a multi-file commit, a polling reader never
  sees a mix of old and new files.
- **Persistence:** stage in one stdio process, commit from another; restart
  the server mid-transaction and commit afterwards.
- **Expiry:** an idle tx past its TTL is refused `tx_expired` with its
  staged diff.
- **Undo:** `undo(batch_id)` of a committed tx reverts every file in it.
- **Free-threaded:** the whole suite passes on 3.14t.

## 9. Risks and open questions

- **Tree thread safety** (§5.5) is the main read-path unknown. Resolve it
  in phase 3.
- **Overlay resolution:** `uses`/`impact` inside a tx are name-matched for
  staged files in v1. Decide after phase 6 whether agents need full
  resolution there.
- **Rebase semantics:** "symbol unchanged since base" uses the symbol's
  byte range hash. Formatting-only changes by others count as conflicts.
  That is conservative, and acceptable.
- **Read-set precision:** leaf-name tracking can refuse safe commits.
  Track the false-conflict rate in the swarm run.
- **Snapshot copy cost and reader-pool memory:** measure in phases 2–3.
- **Cross-process writers** (CLI while the HTTP server runs) still get
  `store_locked` from Ladybug's process lock. Out of scope.
