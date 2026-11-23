# Glyphon — Product & Business Model

Status: draft v0.2 · How Glyphon is shaped, distributed, and monetized.

## 1. Engine, not harness

The world does not need another agent harness. Glyphon has no agent loop, no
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
  `glyphon` (code + embedded Ladybug graph) + `qdrant` (vectors) + embedding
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

Give away the razor; sell blades on subscription. The core is whole and free;
nothing paid is entangled in it.

- **The razor** — the full structural engine: graph, retrieval, structural
  editing, validation. Works completely in `none` embedding mode
  ([embeddings.md](embeddings.md)). Nobody's editing is held hostage by a
  subscription.
- **The primary blade** — hosted EmbeddingGemma2 embeddings (~$10/seat,
  placeholder), served via Cloudflare. Zero-setup semantic retrieval. The
  subscription page explains why the model is fixed and offers self-setup as
  the free-but-effort alternative.
- **Services** — custom per-harness integration, custom language packs,
  enterprise onboarding, support/SLAs. Sellable as labor/expertise regardless
  of the code's public-domain status.
- **Future team/SaaS layer** — hosted shared graph, policy gates, audit logs,
  CI integration. The edit engine already emits a structured report + journal
  per batch ([edit-engine.md](edit-engine.md)) — that is an audit/event stream
  for free; the team layer subscribes to it. This is the natural paid boundary,
  additive to the free core.

Per-harness plugin license fees are explicitly **not** the model: thin wrappers
are easily copied, and under the public-domain dedication the adapters are
also public domain. The blade is the hosted service and the support, not the
wrapper.

## 4. Licensing

Glyphon is dedicated to the **public domain**: no copyright is claimed and no
license file is applied. The rationale is adoption: a public-domain core is
viral — improvements cannot be closed off — giving GPL-like "giving back"
without license friction, which maximizes the installed base the blades sell
into. Monetization is therefore services and subscriptions, not licensing
(§3). The name **Glyphon** is fixed.

**Third-party dependency licenses still apply** to the dependencies themselves
regardless of our code's status. The dependency audit gate stands
([supply-chain.md](supply-chain.md)).

## 5. Business boundaries

- Core stays whole, free, and functional without any paid component.
- Paid layers attach at clean seams: the embedding provider interface
  ([embeddings.md](embeddings.md)) and the batch report/journal event stream.
- The hosted embedding service needs an auth/metering/seat layer the local core
  deliberately lacks — a separate workstream ([roadmap.md](roadmap.md), M4).

## 6. Related

- [design.md](design.md) — thesis and invariants.
- [embeddings.md](embeddings.md) — the primary blade's contract and funnel.
- [supply-chain.md](supply-chain.md) — packaging and distribution mechanics.
