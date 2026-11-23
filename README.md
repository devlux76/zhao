# Glyphon

> **Rebrand in progress:** this project is becoming **Zhao** (爪) —
> *Get a grip on your code.* See [docs/brand.md](docs/brand.md).
> Code identifiers migrate in a dedicated sprint after M3; contracts unchanged.

**The code graph becomes editable.**

Glyphon is a local, structural code-editing engine for LLM agents. It gives a
model a navigable view of a repository's syntax trees and cross-file code
graph, accepts edits as ordinary code snippets aimed at structural addresses,
applies them as byte-precise splices, and validates every result before it
touches disk.

No model training. No custom tokenizers. No AST-as-storage. The model writes
code; Glyphon speaks tree.

- **Structure for addressing** — symbol name-paths and revision-tagged handles
  instead of fragile line numbers and search/replace context.
- **Text for content** — edits are code snippets spliced at node boundaries;
  everything outside the edit ranges stays byte-identical.
- **Graph-aware writes** — rename knows every caller; delete reports every
  dependent; replacements ship with their impact list.
- **Validated by default** — parse-or-reject on every write, all-or-nothing
  transactions, undo journal, optional compile/test gate.

Glyphon is an **engine, not a harness**: one MCP server does the heavy lifting;
thin per-harness adapters connect it to any agent. See [product.md](docs/product.md).

Status: **design phase, draft v0.2** — no implementation yet. Latest stable Python (pinned),
greenfield, supply-chain-hardened.

## Design documents

| Doc | What it covers |
|---|---|
| [design.md](docs/design.md) | Thesis, goals, invariants & policies, prior art, glossary |
| [product.md](docs/product.md) | Engine + adapters, distribution, razor/blades monetization |
| [architecture.md](docs/architecture.md) | Components, runtime, storage layout, concurrency, failure model |
| [storage.md](docs/storage.md) | Ladybug graph schema, repository interface, indexer, vectors |
| [language-packs.md](docs/language-packs.md) | Pack contract, Python/TS, scope model, optional LSP backend |
| [tool-surface.md](docs/tool-surface.md) | The agent-facing API: tools, schemas, errors, worked session |
| [edit-engine.md](docs/edit-engine.md) | Addressing, splices, transactions, validation, undo |
| [embeddings.md](docs/embeddings.md) | Fixed model contract, setup flow, hosting, stability policy |
| [supply-chain.md](docs/supply-chain.md) | Nix build, pinning, dependency policy, packaging, distribution |
| [evaluation.md](docs/evaluation.md) | Hypotheses, benchmarks, acceptance gates |
| [roadmap.md](docs/roadmap.md) | Milestones M0–M6, risks, open decisions |
| [progress.md](docs/progress.md) | Living build checkpoint (updated hourly) |

## Planned quickstart (M3)

```sh
docker compose up           # self-host: engine + optional services
glyphon setup embeddings    # hosted subscription, or point at your EmbeddingGemma2
glyphon mcp                 # serve the tool surface over MCP
```

## License

Public domain. No copyright is claimed on the code in this repository; it is
dedicated to the public domain. Third-party
dependencies retain their own licenses. See [product.md](docs/product.md) and
[supply-chain.md](docs/supply-chain.md).
