# Zhao — Architecture

Status: draft v0.2 · Components and runtime. Storage details: [storage.md](storage.md).

## 1. Components

```mermaid
flowchart TB
    subgraph IF["Agent interfaces"]
        STDIO["MCP stdio"]
        HTTP["MCP streamable-HTTP / SSE"]
    end
    subgraph TS["Tool surface"]
        RT["read tools"]
        WT["write tools"]
    end
    QE["Query engine<br/>where · uses · impact · trail<br/>outline · inspect · search"]
    EE["Edit engine<br/>resolve → splice → validate → apply"]
    subgraph STORE["Repository interface"]
        LB["Ladybug — embedded, in-process<br/>graph + FTS"]
        QD["Qdrant — vectors<br/>(compose service)"]
    end
    IDX["Indexer<br/>walk → hash → parse → extract → store"]
    PP["Parser pool + Language packs"]
    LSP["optional LSP resolution backend"]
    EMB["Embedding provider client<br/>hosted · local · none"]
    LOCAL["dockerized embedder (dev) / user endpoint"]
    CLOUD["Cloudflare hosted (M5)"]

    IF --> TS
    RT --> QE
    WT --> EE
    QE --> STORE
    EE --> STORE
    IDX --> STORE
    IDX --> PP
    LSP -. optional .-> PP
    TS --> EMB
    EMB --> LOCAL
    EMB --> CLOUD
    QE -. semantic rerank .-> EMB
```

One Python process. Ladybug is embedded (in-process, like SQLite) — **not a
service**. Qdrant (vectors) and the embedding runtime are separate containers in
the compose stack ([supply-chain.md](supply-chain.md)). No GPU required.

## 2. Runtime and core dependencies

Latest stable Python, pinned exactly (currently 3.15; see [supply-chain.md](supply-chain.md)). Async server layer; sync core (parsing/indexing CPU-bound, run in
a worker pool). The core closure is **ML-free** — heavy ML dependencies live
only in the optional embedding containers ([supply-chain.md](supply-chain.md)).

| Dep | Role | License |
|---|---|---|
| `tree-sitter` (py-tree-sitter) | parsing, incremental reparse, queries | MIT |
| `tree-sitter-language-pack` (or grammar wheels) | grammars | MIT; verify each |
| `ladybug` (PyPI name to verify) | embedded graph + FTS | MIT |
| `qdrant-client` | vector store client (semantic layer) | Apache-2.0 |
| `mcp` (official Python SDK) | MCP stdio + streamable-HTTP | MIT |
| `fastapi` + `uvicorn` (+ `pydantic`) | loopback HTTP API + schema validation; mounts MCP streamable-HTTP | MIT/BSD |
| `platformdirs` | XDG state paths | BSD |
| stdlib `sqlite3` | undo journal, config cache | PSF |

Every dependency is justified, pinned, and hash-verified
([supply-chain.md](supply-chain.md)). The Qdrant client backs the semantic layer;
the LSP client is an optional extra that degrades gracefully when absent.

## 3. Storage layout

State under `$XDG_STATE_HOME/zhao/` (platformdirs resolves per-OS):

```
zhao/
  repos/<repo-id>/          # repo-id = hash of canonical repo root
    ladybug/                # embedded graph + FTS + vector store
    journal.db              # SQLite undo journal
    tx.db                   # SQLite transaction store (staged edits, op log, read sets)
    config.toml             # resolved repo config snapshot
  config.toml               # global defaults
```

Repo-local `zhao.toml` (committed by the user):

```toml
[languages]
include = ["python", "typescript"]

[index]
respect_gitignore = true
extra_ignore = ["vendor/**"]

[edits]
indent = "auto"                 # auto | "4sp" | "2sp" | "tab"
preview_default = true          # policy P1 (configurable)
strict_rename = true            # policy P2 (configurable)

[embeddings]
provider = "none"               # none | local | hosted (embeddings.md)
endpoint = ""                   # local: verified EmbeddingGemma2 endpoint
contract = "eg2-768"            # model contract version
```

## 4. Concurrency

One server process serves many agents (MCP streamable HTTP) or one (stdio).
The model is Postgres-shaped: **readers never wait for writers, writers never
wait for readers, and writes are optimistic.** Design and rationale:
[specs/http-concurrency.md](specs/http-concurrency.md) (#199).

- **Snapshot reads.** Every read tool runs in `store.read_view`: a pooled
  Ladybug connection inside `BEGIN TRANSACTION READ ONLY`, bound to the
  immutable `Snapshot` (generation, file/def/name maps, memo) that was current
  when the call started. A read sees one consistent generation even while a
  commit lands. Bytes a snapshot still needs after a commit overwrote them are
  kept in the `VersionStore` until no live reader's generation can need them
  (the analogue of Postgres's xmin horizon).
- **One writer at a time.** All graph and file mutation serializes on the
  store's `writer_lock`: the outermost `write_tx`, the committer section
  (verify pre-images → journal → atomic writes → reindex → publish), undo,
  and full reindex. A commit is one graph transaction, published with the next
  `Snapshot` under `publish_lock` (held for microseconds).
- **Optimistic writes.** Write tools plan inside a read view, with no lock
  held, then commit under the writer lock. The committer re-verifies every
  pre-image on disk and checks the plan's **read set** against the
  `CommitRecord` history since the plan's base generation. A conflict is
  refused (`stale_revision`, with `reason: read_set_changed` and what changed),
  never misapplied. Rename and non-forced delete carry the names they depend
  on, so a caller added concurrently refuses them (write skew).
- **Checks run outside the lock.** `check=true` container checks run during
  planning, in parallel with other reads and writes.
- **Transactions.** `begin_transaction` takes no lock; edits with `tx=…` stage
  into a per-repo SQLite tx store (`tx.db`) without touching disk, and
  `commit_transaction` lands the final state as one journal batch through the
  same committer. A failed commit leaves the transaction open with typed
  conflicts. See [tool-surface.md](tool-surface.md) §3.1.
- **Limits.** `ZHAO_READ_CONCURRENCY` (read tools; the reader pool is sized to
  this plus the write limit, since write-path planning also borrows a reader),
  `ZHAO_WRITE_CONCURRENCY`, `ZHAO_CHECK_CONCURRENCY` cap concurrent work.
  Waits are bounded (`ZHAO_MAX_QUEUED_COMMITS` queued writers, `ZHAO_LIMIT_WAIT_S`,
  `ZHAO_READ_WAIT_S`); beyond them a tool refuses `busy` instead of hanging. `status`
  reports occupancy and waiters. A thread in the committer section reads on the writer
  connection, so a commit never waits for a pooled reader.

Measured effect: [eval/b5/results-concurrency.md](../eval/b5/results-concurrency.md).

## 5. Failure model

- Parser crash on a file ⇒ file marked `unindexed`, reported explicitly; rest
  of repo usable; `text_edit` escape hatch available.
- An explicitly requested container check gates a proposed edit before it is
  written. Failure reports `check_failed` with the check result.
- Stale revision ⇒ reject with current revision + re-resolved candidates (I3).
- Ambiguous address ⇒ reject with candidate list (I2).
- Embedding endpoint wrong model/version ⇒ refuse with clear error, never
  silent degradation ([embeddings.md](embeddings.md)).
- No partial writes: atomic temp-file + rename per file, journal across files (I4).

## 6. Related

- [storage.md](storage.md) — graph schema, indexer, vectors, repository interface.
- [language-packs.md](language-packs.md) — pack contract, scope, optional LSP.
- [edit-engine.md](edit-engine.md) — addressing, splices, transactions.
- [embeddings.md](embeddings.md) — provider client and model contract.
- [supply-chain.md](supply-chain.md) — build, packaging, compose topology.
- [tool-surface.md](tool-surface.md) — the API these components expose.
