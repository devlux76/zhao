# Zhao — Product & Business Model

Status: draft v0.2 · How Zhao is shaped, distributed, and monetized.

## 1. Engine, not harness

The world does not need another agent harness. Zhao has no agent loop, no
model, no conversation — it is a **tool server**. The product is:

- **One core MCP server** (Python): indexer, graph, edit engine, validation,
  journal, embedding client. All the heavy lifting, harness-agnostic, single
  codebase. The core imports nothing harness-specific.
- **Thin per-harness adapters**: MCP config, prompt guidance ("outline before
  read"), permission mapping (dry-run ↔ harness approval), diff rendering, repo
  auto-activation, native commands. Mostly glue, not forks.

This is the Serena distribution model: the value is in the server; the clients
are cheap. The defensible asset is the graph + edit engine + validation
invariants, not the loop.

## 2. Distribution

Two packagings, one codebase ([supply-chain.md](supply-chain.md)):

- **Docker MCP Catalog/Toolkit** — a slim Nix-built OCI image for mass
  distribution. The engine + embedded Ladybug graph fit the Toolkit's
  1-CPU/2GB-per-container budget; the semantic layer adds a Qdrant container and
  hosted embeddings. Submitted via PR to the Docker MCP Registry; Docker builds,
  signs, SBOMs it.
- **Compose (dev / self-host power users)** — full stack, no Toolkit limits:
  `zhao` (code + embedded Ladybug graph) + `qdrant` (vectors) + embedding
  service. Ladybug is embedded, never a separate service; Qdrant is a standard
  compose block.

Reference adapters (free): **OpenCode first** — it is the harness this engine
is built and tested in, so the adapter can be dogfooded end-to-end by the same
agent that develops the core. Claude Code and Codex adapters are built by
their respective harness teams against the published adapter spec. An
**adapter spec + conformance suite** lets third parties build their own. The
tool surface is versioned (`surface: 1`) so adapters have a stable contract
([tool-surface.md](tool-surface.md)).

## 3. Monetization: razors and blades

Give away the razor; sell blades separately. The core engine is whole,
language-neutral, and free; paid products attach through clean, versioned plugin
and service contracts rather than entangling core internals.

- **The razor** — the full structural engine (`zhao` / `zhao-mcp`): embedded
  Ladybug graph, conservative resolution engine, structural byte-splice editing,
  validation gate, undo journal, and the public Pack SDK (`zhao.sdk`).
  Ships free and works in `none` embedding mode ([embeddings.md](embeddings.md)).
- **Language-pack blades (`zhao-pack-<lang>`)** — standalone, separately
  packaged and separately marketed plugins discovered via standard entry points
  ([specs/pack-plugin-split.md](specs/pack-plugin-split.md)). Each pack owns its
  grammar pin, scope/resolution rules, rename hooks, and container check spec,
  and can be distributed, licensed, and priced per language or bundle.
- **Hosted semantic blade** — hosted EmbeddingGemma2 embeddings (~$10/seat,
  placeholder), served via Cloudflare Workers AI (`embeddinggemma-2`). Zero-setup
  semantic retrieval, with self-setup documented as an alternative.
- **Services** — custom per-harness integration, bespoke/proprietary language
  packs, enterprise onboarding, support/SLAs.
- **Future team/SaaS layer** — hosted shared graph, policy gates, audit logs,
  CI integration, subscribing to the engine's structured batch/journal stream
  ([edit-engine.md](edit-engine.md)).

Per-harness MCP wrapper fees are explicitly **not** the model: thin harness
configs stay free so adoption of the core engine is frictionless.

## 4. Licensing

The **Zhao core engine** (`zhao`) and reference harness adapters are dedicated
to the **public domain**: no copyright is claimed on the core engine, maximizing
frictionless adoption of the runtime and `zhao.sdk` plugin standard. The
name **Zhao** is fixed.

**Standalone language packs (`zhao-pack-*`) are separate distributions** with
their own package metadata and licensing boundaries so each language pack can be
marketed and licensed independently prior to public release. **Third-party
dependency licenses still apply** to the dependencies themselves regardless of
core's public-domain status ([supply-chain.md](supply-chain.md)).

## 5. Business boundaries

- Core (`zhao`) stays language-neutral, free, and operational with zero
  language packs or paid services installed.
- Paid/marketed layers attach exclusively at clean public seams:
  1. `zhao.sdk` + `entry_points(group="zhao.packs")` for language packs
     ([specs/pack-plugin-split.md](specs/pack-plugin-split.md)).
  2. The embedding provider interface ([embeddings.md](embeddings.md)).
  3. The batch report/journal event stream ([edit-engine.md](edit-engine.md)).
- The hosted embedding service needs an auth/metering/seat layer the local core
  deliberately lacks — a separate workstream ([roadmap.md](roadmap.md), M5).

## 6. Related

- [design.md](design.md) — thesis and invariants.
- [embeddings.md](embeddings.md) — the primary blade's contract and funnel.
- [supply-chain.md](supply-chain.md) — packaging and distribution mechanics.
