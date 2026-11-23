# Glyphon — Decision Log

Status: draft v0.2 · The "why" behind the design, in the order decided. Each
entry: decision, rationale, where it lives. All agreed with the operator unless
marked open. This is the review artifact for the design discussion.

## D1 — No training; structure for addressing, text for content
The model writes code; the engine speaks tree. The tree is an addressing/
validation layer over source text, not a storage format. Rejected: AST-tokenized
training, AST-as-storage, pure search/replace. → [design.md](design.md).

## D2 — Engine, not harness; core MCP server + thin adapters
The world doesn't need another harness. One harness-agnostic MCP server does the
heavy lifting; per-harness adapters are glue. Reference adapters: OpenCode,
Claude Code, Cursor; adapter SDK for third parties. → [product.md](product.md).

## D3 — Public domain; razors/blades monetization
Operator (IP counsel) decision: AI-generated code is public domain; no license
file; name Glyphon locked, IP cleared. Give away the razor (full structural
engine, `none` mode), sell blades (hosted embeddings subscription, support,
future team/SaaS). Dependency licenses still apply. → [product.md](product.md).

## D4 — LadybugDB as the embedded graph engine
Don't hand-roll graph storage. Kuzu was archived (Oct 2025, team acqui-hired);
**LadybugDB** is the active MIT successor — embedded, Cypher, native FTS.
Ladybug holds the graph + FTS; vectors live in Qdrant (D20). Pin version;
repository interface; export/import escape; B5 + spike smoke test. Verify PyPI
name. → [storage.md](storage.md).

## D5 — Qdrant demoted to optional scale-out (SUPERSEDED by D20)
Originally demoted Qdrant to optional scale-out. Reversed by operator decision:
Qdrant is the default vector store. See D20. → [storage.md](storage.md).

## D6 — Nix as build system, not NixOS guest
Supply-chain goal: hash-pinned inputs, flake.lock, reproducible builds →
`dockerTools.buildLayeredImage` slim OCI image. NixOS-as-guest adds OS attack
surface with no integrity gain. s6-overlay if in-image supervision is wanted.
→ [supply-chain.md](supply-chain.md).

## D7 — Compose topology; Ladybug is embedded, not a service
Compose for dev/self-host (no Toolkit limits): glyphon (code + embedded Ladybug
graph) + qdrant (vectors) + embedder. Ladybug is a library in our process, never
a separate microservice; Qdrant is a standard compose block (D20).
→ [supply-chain.md](supply-chain.md).

## D8 — Pin exact versions + hashes; never float @latest
`@latest` floats and is itself the supply-chain attack vector. Pin versions +
hashes + image digests; update deliberately on a cadence (flake update → review
→ test → commit lock). Current and verified. → [supply-chain.md](supply-chain.md).

## D9 — Dependency policy: minimize + verify, hand-roll glue only
Operator intent = avoid the node_modules nightmare of unexplained transitive
bloat, not reimplement engines. Justify every direct dep; minimized Nix-visible
closure; hand-roll glue; never hand-roll parsers/DB/crypto/protocol. The 10kloc
figure retires as a mandate, survives as a glue smell-test. Core closure ML-free.
→ [supply-chain.md](supply-chain.md).

## D10 — Embedding model fixed: EmbeddingGemma2
Runtime-agnostic, model-fixed. Text-only 270M, 768-dim MRL, 8K context,
Apache-2.0. Fixing the model guarantees vector parity by construction. Not a
user choice. → [embeddings.md](embeddings.md).

## D11 — Setup flow and funnel
Auto-detect local endpoints → "do you have EmbeddingGemma2?" → yes: register +
verify endpoint → no: subscribe (hosted) or self-setup guide then register.
Client applies task prefixes; endpoint verified (model/dims/normalization/
contract). Three states: hosted | local | none (razor). Hosting menu is a hosting
choice, not a model choice. → [embeddings.md](embeddings.md).

## D12 — Model-contract stability: major version + one-year runway
Model change = full major version; one-year dual-runway to re-embed before
forced upgrade. Minor/patch never touch vectors. Contract-versioned collections;
resumable `reembed`; version negotiation; hosted serves both for a year; sunset
with clear error. Razor immortal; self-hosters own their stack (no remote kill).
→ [embeddings.md](embeddings.md).

## D13 — Spike-first ordering
The unproven thesis is model usability of the surface (H0), not engine
correctness. M0 = ~200-line write spike + agent on 20 tasks + Ladybug smoke test,
before full read-side investment. → [roadmap.md](roadmap.md), [evaluation.md](evaluation.md).

## D14 — Optional LSP resolution backend
Tree-sitter-only rename accuracy is the weakest joint. LSP as an optional backend
behind the language-pack scope/import interface (M3+); tree-sitter fallback;
zero-service invariant preserved; accuracy a spectrum. → [language-packs.md](language-packs.md).

## D15 — Strictness: invariants fixed, policies configurable
Correctness invariants (I1–I6) never configurable. Policies (preview default P1,
strict rename P2) configurable per repo/deployment for trusted autonomous
workflows. → [design.md](design.md), [edit-engine.md](edit-engine.md).

## D16 — Distribution: Docker MCP Catalog + compose
Catalog single image (1CPU/2GB, explicit mounts, signing/SBOM, streamable-HTTP)
via PR to the Docker MCP Registry; compose for dev/self-host. Custom catalogs =
enterprise blade. → [supply-chain.md](supply-chain.md), [product.md](product.md).

## D17 — Dev embedder dockerized; hosted endpoint built near the end
For dev/test use the dockerized embedder container (even though a local
EmbeddingGemma2 exists) — tests the real containerized path, avoids inference
bills. Cloudflare hosted endpoint (auth/metering/seats) built at M5, near the
end. → [embeddings.md](embeddings.md), [roadmap.md](roadmap.md).

## D18 — Python, latest stable, pinned
Language confirmed: Python (not Go). Go's cgo tax on the two native engines
(tree-sitter, Ladybug) erodes its distribution/supply-chain edge; Python's clean
FFI plus Docker/Nix distribution wins. Standard: **latest stable Python** (no
legacy debt), pinned by exact version + hash in Nix; the exact pin is the newest
release with native-engine wheels (3.15 current; 3.14 until Ladybug/tree-sitter
ship 3.15 wheels). Advance deliberately (D8), never a floating tag.
→ [architecture.md](architecture.md), [supply-chain.md](supply-chain.md).

## D19 — FastAPI for the HTTP surface
FastAPI + uvicorn (+ pydantic) for the loopback HTTP API; pydantic validation
maps to the structured tool schemas and error taxonomy; can mount MCP
streamable-HTTP. Justified MIT/BSD deps; resolves the stdlib-only alternative.
→ [architecture.md](architecture.md), [tool-surface.md](tool-surface.md).

## D20 — Qdrant is the default vector store (supersedes D5)
Operator does not trust Ladybug with the whole package (graph + FTS + vectors)
at its current maturity; NaviX vector search is new. Split responsibilities:
**Ladybug = graph + FTS (embedded); Qdrant = vectors (a standard docker-compose
block, not optional).** Qdrant is mature, Apache-2.0, proven in production. The
structural razor (`none` mode) still runs on embedded Ladybug alone; Qdrant is
present whenever the semantic layer is active.
→ [storage.md](storage.md), [supply-chain.md](supply-chain.md).

## Open (see roadmap.md §3)
Task-run isolation; Ladybug PyPI name; pricing.
