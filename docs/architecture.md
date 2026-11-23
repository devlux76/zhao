# Glyphon — Architecture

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

State under `$XDG_STATE_HOME/glyphon/` (platformdirs resolves per-OS):

```
glyphon/
  repos/<repo-id>/          # repo-id = hash of canonical repo root
    ladybug/                # embedded graph + FTS + vector store
    journal.db              # SQLite undo journal
    config.toml             # resolved repo config snapshot
  config.toml               # global defaults
```

Repo-local `glyphon.toml` (committed by the user):

```toml
[languages]
include = ["python", "typescript"]

[check]
command = "pytest -x -q"        # check gate; empty = syntax-only
timeout_s = 300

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

Reads concurrent; writes serialize per repo behind a lock; the indexer shares
the lock for store transactions (single-writer — Ladybug's model). A write in
flight blocks re-indexing of its files until commit. Ladybug concurrent writes
are experimental upstream; we do not rely on them ([storage.md](storage.md)).

## 5. Failure model

- Parser crash on a file ⇒ file marked `unindexed`, reported explicitly; rest
  of repo usable; `text_edit` escape hatch available.
- Check gate failure ⇒ edits stay applied (syntax passed), report `check_failed`
  with output; `undo` reverts.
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
