# Glyphon

**The code graph becomes editable.**

Glyphon is a standalone, local code-editing harness for LLM agents. It gives a
model a navigable view of a repository's syntax trees and cross-file code
graph, accepts edits as ordinary code snippets aimed at structural addresses,
applies them as byte-precise splices, and validates every result before it
touches disk.

No model training. No custom tokenizers. No AST-as-storage. The model writes
code; Glyphon speaks tree.

- **Structure for addressing** — symbol name-paths and revision-tagged handles
  instead of fragile line numbers and search/replace context.
- **Text for content** — edits are code snippets, spliced at node boundaries;
  everything outside the edit ranges stays byte-identical.
- **Graph-aware writes** — rename knows every caller; delete reports every
  dependent; replacements ship with their impact list.
- **Validated by default** — parse-or-reject on every write, dry-run previews,
  all-or-nothing transactions, undo journal, optional compile/test gate.

Status: **design phase** — no implementation yet. Python ≥ 3.12, greenfield.

## Design documents

| Doc | What it covers |
|---|---|
| [docs/design.md](docs/design.md) | Thesis, goals, prior art, invariants, glossary |
| [docs/architecture.md](docs/architecture.md) | Components, graph schema, indexer, language packs, servers |
| [docs/tool-surface.md](docs/tool-surface.md) | The agent-facing API: tools, schemas, errors, worked session |
| [docs/edit-engine.md](docs/edit-engine.md) | Addressing, splices, transactions, validation, undo |
| [docs/evaluation.md](docs/evaluation.md) | Hypotheses, benchmarks, acceptance gates |
| [docs/roadmap.md](docs/roadmap.md) | Milestones, risks, licensing, open decisions |

## Planned quickstart (M2)

```sh
pip install glyphon
glyphon index --repo .            # build the graph
glyphon mcp                       # serve the tool surface over MCP (stdio)
```

## License

Public domain. No copyright is claimed on the code in this repository; it is
dedicated to the public domain (operator decision — see
[docs/roadmap.md](docs/roadmap.md) §3). Third-party dependencies retain their
own licenses.
