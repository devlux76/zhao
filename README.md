# Zhao · 爪

> *Get a grip on your code.* See the [brand field guide](brand_bible/zhao-brand.html)
> and [brand bible](docs/brand.md).

**The code graph becomes editable.**

Zhao is a local, structural code-editing engine for LLM agents. It gives a
model a navigable view of a repository's syntax trees and cross-file code
graph, accepts edits as ordinary code snippets aimed at structural addresses,
applies them as byte-precise splices, and validates every result before it
touches disk.

No model training. No custom tokenizers. No AST-as-storage. The model writes
code; Zhao speaks tree.

- **Structure for addressing** — symbol name-paths and revision-tagged handles
  instead of fragile line numbers and search/replace context.
- **Text for content** — edits are code snippets spliced at node boundaries;
  everything outside the edit ranges stays byte-identical.
- **Graph-aware writes** — rename knows every caller; delete reports every
  dependent; replacements ship with their impact list.
- **Validated by default** — parse-or-reject on every write, all-or-nothing
  transactions, undo journal, optional compile/test gate.

Zhao is an **engine, not a harness**: one MCP server does the heavy lifting;
thin per-harness adapters connect it to any agent. See [product.md](docs/product.md).

Status: **M3 complete** — 20-tool MCP surface, cross-file rename, byte-faithful
writes. See [progress.md](docs/progress.md). Python 3.14+ (pinned), supply-chain-hardened.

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

## Quickstart

```sh
uv sync --extra dev    # pinned, reproducible environment
uv run zhao-mcp        # serve the tool surface over MCP (stdio)
```

State lives in `ZHAO_STATE_DIR` when set; `GLYPHON_STATE_DIR` is still honoured
for pre-rebrand installations. See the
[OpenCode adapter](adapters/opencode/README.md), the
[Claude Code plugin](adapters/claude-code/README.md) and the
[Command Code plugin](adapters/command-code/README.md) for registration.

Prepare the Docker images for container checks with this command.

```sh
uv run zhao images refresh
```

Refresh pulls the packs' `:latest` images or rebuilds derived images and
prints the old and new digests. Use the read-only MCP `read` tool (`path`, `offset`, `limit`) to page any repo
text file in plain, un-numbered content. Use the read-only MCP `check` tool on tracked
files or an explicit file list. Over stdio — the supported release surface —
`check` is trusted-local: an explicit `repo_path` may name any local
repository, exactly like the CLI, and is not bounded by `activate_repo`. The
same handler is registered over HTTP, but HTTP is not yet a supported release
surface for this tool (no active-root gate; auth/concurrency remain in the
audit, #74). Current built-in checks verify syntax/parse validity only — not
typechecking or tests. For edits, set `apply: true` and `check: true` to
require a successful check before writing. Checks use local images and
isolated, read-only source snapshots. See the
[check tool contract](docs/tool-surface.md#2-read-tools).

## License

Public domain. No copyright is claimed on the code in this repository; it is
dedicated to the public domain. Third-party
dependencies retain their own licenses. See [product.md](docs/product.md) and
[supply-chain.md](docs/supply-chain.md).

## Python validation targets

Zhao's own Python requirement is separate from the code it inspects. Python
edits and diagnostics use the minimum minor version allowed by the active
root's `pyproject.toml` → `project.requires-python`. A `.python-version`
development pin does not raise that minimum. To explicitly override the
syntax target (including for a repository without packaging metadata), set
`ZHAO_PYTHON_TARGET=3.12` in the MCP server's environment.

Missing, invalid, or lower-bound-free metadata produces an actionable
validation error; Zhao does not assume its host version. Supported older
grammars use CPython's best-effort AST `feature_version`; other targets need
a matching interpreter discoverable with `uv python find` (no automatic
installation). Results expose `python_validation` with the target, source,
validator, and `minimum-only` coverage. This checks syntax, not imports,
stdlib API availability, types, or every version in a compatibility matrix.
Tree-sitter parsing remains an additional gate.

Python container checks use `python:<target>`. Run `zhao images refresh` from
the target repository root, with the same override if used, to prepare that
image. Other language images are unchanged.

Python writes fail closed when the post-edit file still fails the target
grammar, even if the pre-edit file already failed. Repairing all existing
errors is allowed; an unrelated existing error cannot disable the guard.
Image refresh skips unresolved target-dependent images with a warning and
continues refreshing the other packs. The CLI fails if no image was refreshed.
