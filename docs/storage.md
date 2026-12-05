# Zhao — Storage

Status: draft v0.2 · The graph, vectors, and indexer.

## 1. Graph engine: LadybugDB (embedded)

We do not hand-roll a graph or vector store. The **graph** engine is
**LadybugDB** — the active, MIT-licensed community successor to Kuzu (Kuzu was
archived in October 2025 when its team was acqui-hired; Ladybug continues the
embedded/columnar/typed-Cypher design with native full-text search). **Vectors
live in Ladybug too**, in its `vector` extension's HNSW index, so graph, FTS and
vector search are one engine and one query (§4, [specs/vector-trail.md](specs/vector-trail.md)).

Properties that matter here:
- **Embedded, in-process** (like SQLite) — no server, no service container.
- **Cypher** property-graph queries — `where`/`uses`/`impact` are native
  traversals, not recursive SQL CTEs.
- **Native FTS** — identifier search.
- **Native vector index** (`vector` extension, HNSW, cosine) — semantic search,
  joinable with graph traversals in one Cypher query (§4).
- **MIT**, single-file/dir storage, serializable ACID, multi-core reads.

Cautions (accepted with eyes open):
- Young fork, monthly release churn; 0.22's headline was checkpoint/data-
  integrity fixes. **Pin a version**; do not ride latest ([supply-chain.md](supply-chain.md)).
- **0.22 pin (issue #58)**: `ladybug>=0.22,<0.23`. 0.23 rewrites stores to
  storage v53. `activate_repo` records the writer version beside the store and,
  on a storage-version mismatch or corrupted WAL, quarantines the unreadable
  store (keeping the per-repo journal) and rebuilds it with a `rebuilt` notice.
  Recovery is serialized across processes by an exclusive flock next to the
  store (`<store>.recovery.lock`). Every activation takes that lock *before*
  opening the database and holds it through open/schema-init and through
  quarantine/reopen, then releases it before returning the graph (Ladybug's own
  store lock covers the open handle). A normal opener therefore cannot enter the
  quarantine window and recreate the store while recovery has the old database
  renamed aside; its wait is bounded and expires as `store_locked`.
- Concurrent writes experimental upstream — we never use them: one writer per
  store (`writer_lock`), many readers.

### 1.1 Connections, transactions and snapshots (#199)

Measured on the 0.22 pin: a `Database` serves several `Connection`s; queries
release the GIL; `BEGIN TRANSACTION READ ONLY` gives a consistent MVCC snapshot;
a second concurrent writer is refused at once; a nested `BEGIN` raises **and
aborts the outer transaction** (so nesting is counted in Python, never sent);
FTS works on extra connections.

- `store.conn` is the **writer** connection. `write_tx(store)` takes
  `writer_lock`, opens one explicit transaction (nested blocks are counted),
  and on exit builds the next `Snapshot`, then commits and swaps it in under
  `publish_lock`. `replace_file`, `remove_file`, `set_resolved` and the
  pack-stamp writes all run inside it, so a multi-file commit becomes visible
  at once, never file by file.
- `store.readers` is a LIFO `ReaderPool` (`ZHAO_READ_CONCURRENCY`
  connections). `read_view(store)` checks one out, opens
  `BEGIN TRANSACTION READ ONLY`, and binds it and the current `Snapshot` to the
  thread; `rows()` called outside any view opens a short one itself. Closing
  the store drains checked-out readers (bounded).
- `Snapshot` is immutable: generation, file/meta/def/name maps (lazily built
  once per generation under `snap.lock`) and a memo for resolver caches.
  Store-level caches belong to the writer only.
- `VersionStore` keeps file bytes that a commit overwrote while a reader at an
  older generation may still read them; it prunes to the oldest live reader's
  generation (never past the published one) under a byte cap
  (`ZHAO_VERSION_BYTES`).
- The committer (`zhao.committer`) records a `CommitRecord(gen, batch_id,
  paths, names)` per commit in a bounded ring (`ZHAO_COMMIT_HISTORY`, default
  4096); plans made at an older generation are validated against it.
- `epoch` is a fresh token per open: generations restart at each open, so a
  transaction's `base_gen` is only comparable within the same epoch.
- Beside the journal, `tx.db` (SQLite) holds open transactions: pinned base
  bytes, staged bytes, the op log, read sets; idle ones expire
  (`ZHAO_TX_IDLE_TTL`) and are swept on open.
- Columnar heart is analytical; our shape is point lookups + bounded BFS +
  frequent small writes. Upstream added lookup joins and low-latency work for
  this; **prove it in the B5 gate and the M0 spike smoke test**
  ([evaluation.md](evaluation.md)).
- Verify the PyPI package name at implementation (`ladybug` vs `ladybugdb`).

## 2. Repository interface

Marry the interface, not the engine. All storage access goes through a
repository interface so the engine is swappable:

```python
class Repository(Protocol):
    def upsert_file(self, file: FileRecord, symbols, refs) -> None: ...
    def symbols(self, path, name_path=None) -> list[Symbol]: ...
    def refs_to(self, symbol_id) -> list[Ref]: ...
    def impact(self, symbol_id, depth, budget) -> list[list[Symbol]]: ...
    def vector_upsert(self, collection, ids, vectors) -> None: ...
    def vector_search(self, collection, query, k) -> list[Hit]: ...
    def fts(self, text, limit) -> list[Symbol]: ...
    def export(self) -> ExportBundle: ...   # escape hatch
    def import_(self, bundle) -> None: ...
```

Ladybug backs the graph, FTS **and `vector_*`** by default (`VectorStore`,
[specs/vector-trail.md](specs/vector-trail.md) §3); Qdrant may back `vector_*`
as opt-in scale-out. export/import is the migration escape hatch.

## 3. Property graph schema (Cypher sketch)

```cypher
CREATE NODE TABLE File(
  path STRING, lang STRING, sha256 STRING, mtime_ns INT64,
  indexed_at INT64, PRIMARY KEY(path));

CREATE NODE TABLE Symbol(
  id INT64, file STRING, name_path STRING, kind STRING,
  start_byte INT64, end_byte INT64, body_start INT64, body_end INT64,
  sig_hash STRING, PRIMARY KEY(id));

CREATE NODE TABLE Ref(
  id INT64, file STRING, target_name STRING, kind STRING,
  start_byte INT64, end_byte INT64, resolved BOOL, PRIMARY KEY(id));

CREATE NODE TABLE DesignNode(
  id INT64, doc_path STRING, section STRING, body STRING, PRIMARY KEY(id));

CREATE REL TABLE DEFINES(FROM File TO Symbol);
CREATE REL TABLE USES(FROM Ref TO Symbol);        // resolved refs
CREATE REL TABLE IN_SYMBOL(FROM Ref TO Symbol);   // containing symbol
CREATE REL TABLE IMPORTS(FROM File TO File);
CREATE REL TABLE GOVERNS(FROM DesignNode TO Symbol);
```

```mermaid
flowchart LR
    F["File<br/>path · lang · sha256"]
    S["Symbol<br/>name_path · kind · byte ranges"]
    R["Ref<br/>target_name · kind · resolved"]
    D["DesignNode<br/>doc_path · section"]
    F -->|DEFINES| S
    R -->|USES| S
    R -->|IN_SYMBOL| S
    F -->|IMPORTS| F
    D -->|GOVERNS| S
```

`impact` is a bounded BFS over `USES`/`IN_SYMBOL` reversed; `uses` is a direct
traversal; `where` uses FTS + exact match. Unresolved refs are kept and surfaced
with `resolved: false` (never silently dropped).

## 4. Vectors and full-text

- **Vector collections keyed by `(repo, contract-version)`** — the embedding
  model contract is versioned ([embeddings.md](embeddings.md)). Within a major
  version, one collection; during a model migration's one-year runway, two
  coexist (the managed exception).
- **Ladybug is the default vector store** (D20 superseded by
  [specs/vector-trail.md](specs/vector-trail.md) V2): one `Embedding` row per
  definition, keyed by the symbol id, in the same database as the graph, so a
  vector hit is a graph node and seeds a traversal without a lookup. Vector
  search is a core capability, never optional; only the embedder endpoint is
  configurable. Qdrant may back the same `VectorStore` interface as opt-in
  scale-out when one repo outgrows the embedded index.
- FTS index on `Symbol.name_path` for identifier search.

## 5. Indexer

Pipeline per file: **walk → hash → parse → extract → store**.

- Walk: `git ls-files` when available (respects .gitignore), else directory walk
  with ignore rules; build artifacts excluded by default.
- Hash: sha256; unchanged ⇒ skip (incremental).
- Parse: tree-sitter via the parser pool; trees cached per (path, revision).
- Extract: language-pack queries yield symbols (with body ranges) and refs.
- Store: single transaction per file; cross-file resolution deferred over dirty
  files' import edges.
- Freshness (I6): queries check file hashes for touched files; stale files
  re-indexed synchronously before answering. Optional watcher pre-warms but is
  never required for correctness.
- Design nodes: markdown headings from `docs/`; `governs` links via an explicit
  convention.
- Single-writer; checkpoint/WAL behavior pinned to a tested Ladybug version.

## 6. Performance gate

B5 ([evaluation.md](evaluation.md)) targets the Ladybug graph: cold index
≥ 500 files/s/core; incremental single-file update < 50 ms; where/uses/impact
p95 < 100 ms on a 10k-file repo. Qdrant vector upsert/search is benchmarked
separately. The M0 spike includes Ladybug (graph) and Qdrant (vector) smoke
tests before the schema is committed.

## 7. Related

- [architecture.md](architecture.md) — where storage sits in the system.
- [embeddings.md](embeddings.md) — model contract and collection versioning.
- [language-packs.md](language-packs.md) — extraction queries and resolution.
- [evaluation.md](evaluation.md) — B4 round-trip, B5 performance.
