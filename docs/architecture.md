# Glyphon — Architecture

Status: draft v0.2 · Components and runtime. Storage details: [storage.md](storage.md).

## 1. Components

```
                    ┌──────────────────────────────────────────────────┐
                    │              Agent interfaces                    │
                    │  MCP server (stdio)  ·  MCP streamable-HTTP/SSE  │
                    └─────────────────────┬────────────────────────────┘
                                          │ tool calls
                    ┌─────────────────────▼────────────────────────────┐
                    │                 Tool surface                     │
                    │   read tools              write tools            │
                    └────────┬──────────────────────────┬──────────────┘
                             │                          │
             ┌───────────────▼──────────┐    ┌──────────▼─────────────┐
             │      Query engine        │    │      Edit engine       │
             │ where/uses/impact/trail  │    │ resolve → splice →     │
             │ outline/inspect/search   │    │ validate → apply       │
             └───────────────┬──────────┘    └──────────┬─────────────┘
                             │                          │
             ┌───────────────▼──────────────────────────▼─────────────┐
             │            Repository interface (storage.md)           │
             │   Ladybug (embedded, in-process: graph + FTS + vector) │
             │   optional Qdrant client (scale-out vectors)           │
             └───────────────▲────────────────────────────────────────┘
                             │ upsert
             ┌───────────────┴────────────────────────────────────────┐
             │                      Indexer                           │
             │   walk → hash → parse → extract → store (incremental)  │
             └───────────────▲────────────────────────────────────────┘
                             │ trees
             ┌───────────────┴────────────────────────────────────────┐
             │   Parser pool + Language packs (language-packs.md)     │
             │   optional LSP resolution backend (behind pack iface)  │
             └────────────────────────────────────────────────────────┘

   Embedding provider client (embeddings.md): hosted | local | none
     local → dockerized embedder (dev) / user endpoint;  hosted → Cloudflare (M5)
```

One Python process. Ladybug is embedded (in-process, like SQLite) — **not a
service**. Optional Qdrant and the embedding runtime are separate containers in
the compose stack ([supply-chain.md](supply-chain.md)). No GPU required.

## 2. Runtime and core dependencies

Latest stable Python, pinned exactly (currently 3.15; see [supply-chain.md](supply-chain.md)). Async server layer; sync core (parsing/indexing CPU-bound, run in
a worker pool). The core closure is **ML-free** — heavy ML dependencies live
only in the optional embedding containers ([supply-chain.md](supply-chain.md)).

| Dep | Role | License |
|---|---|---|
| `tree-sitter` (py-tree-sitter) | parsing, incremental reparse, queries | MIT |
| `tree-sitter-language-pack` (or grammar wheels) | grammars | MIT; verify each |
| `ladybug` (PyPI name to verify) | embedded graph + FTS + vector | MIT |
| `mcp` (official Python SDK) | MCP stdio + streamable-HTTP | MIT |
| `fastapi` + `uvicorn` (+ `pydantic`) | loopback HTTP API + schema validation; mounts MCP streamable-HTTP | MIT/BSD |
| `platformdirs` | XDG state paths | BSD |
| stdlib `sqlite3` | undo journal, config cache | PSF |

Every dependency is justified, pinned, and hash-verified
([supply-chain.md](supply-chain.md)). Optional extras (Qdrant client, LSP client)
degrade gracefully when absent.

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
