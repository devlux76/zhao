# Glyphon — Supply Chain & Packaging

Status: draft v0.2 · The goal is to **defeat supply-chain attacks**. Build,
pinning, dependency policy, and distribution. Rationale: [decisions.md](decisions.md)
D6–D9, D16.

## 1. Nix as the build system (not the guest OS)

The supply-chain win comes from Nix **as the build system**: every input —
library, tool, base layer — pinned by cryptographic hash in a lockfile
(`flake.lock`), builds reproducible (same inputs ⇒ bit-identical output,
verifiable by anyone). A poisoned upstream release cannot enter a build unless
we deliberately change the pin and review it.

We build a **slim standard OCI image** via `dockerTools.buildLayeredImage` from
pinned Nix closures. We do **not** run NixOS as the container guest: a full OS +
systemd inside the container adds attack surface and zero extra supply-chain
guarantee over a slim image built by the same Nix. If declarative service
supervision is wanted inside an image, s6-overlay provides it without the OS.

## 2. Pinning policy

**Pin exact versions + hashes + image digests. Never float `@latest`.** A
floating tag lets a compromised upstream release flow into the build
automatically — precisely the attack we harden against.

Stay current without floating: update deliberately on a cadence —
`nix flake update`, review the diff, test, commit the new lock. Current *and*
verified.

**Python standard:** latest stable release (no legacy debt), pinned by exact
version + hash. The pin is the newest release for which our native engines
(Ladybug, tree-sitter) publish wheels — 3.15 is current; pin 3.14 only until
3.15 wheels land, then bump. Advance deliberately, never a floating tag.

## 3. Dependency policy

Avoid the node_modules nightmare: thousands of unexplained, unremovable
transitive deps. The policy (converged, [decisions.md](decisions.md) D9):

- **Justify every direct dependency** in a manifest: what it does, why it
  exists, license, pin.
- **Minimize the closure**, visible in full via Nix; no dependency whose
  purpose cannot be explained.
- **Hand-roll glue and thin utilities** where a dependency would be
  disproportionate (the left-pad class). The ~10kloc figure is a *smell-test for
  glue*, not a mandate to reimplement engines.
- **Never hand-roll load-bearing infrastructure**: parsers, databases, crypto,
  protocol stacks. Hand-rolling these *creates* vulnerabilities.
- **Core closure is ML-free.** Heavy ML trees (torch, transformers) live only in
  optional embedding containers, never in the engine.

### Direct dependency manifest (core)

| Dep | Why it exists | License |
|---|---|---|
| tree-sitter | parsing/queries; decades of grammar correctness | MIT |
| ladybug | embedded graph+FTS; do not hand-roll a DB | MIT |
| qdrant-client | vector store client (semantic layer); mature, proven | Apache-2.0 |
| mcp SDK | protocol implementation; protocol churn makes hand-roll a trap | MIT |
| fastapi + uvicorn + pydantic | loopback API + schema validation; hand-rolled HTTP is a vulnerability source | MIT/BSD |
| platformdirs | XDG paths across OSes | BSD |
| stdlib sqlite3 | undo journal; zero extra dep | PSF |

## 4. CI audit gate

Before any release: every runtime dependency (including each tree-sitter
grammar) is permissive-licensed; no GPL/AGPL in the core distribution; closure
reviewed; pins + hashes verified; optional extras isolated so their licenses
never infect the core.

## 5. Packaging: two paths, one codebase

- **Catalog image** — slim Nix-built OCI image: engine + embedded Ladybug
  graph; the semantic layer adds a Qdrant container + hosted embeddings.
- **Compose (dev / self-host)** — full stack, no Toolkit limits:

```yaml
services:
  glyphon:        # our code + embedded Ladybug graph (NOT a separate DB service)
    image: glyphon: pinned-digest
    volumes: [ "<repo>:/repo", "glyphon-state:/state" ]
  qdrant:         # vectors — standard block (D20)
    image: qdrant/qdrant: pinned-digest
  embedder:       # dev/test default: dockerized EmbeddingGemma2 (embeddings.md)
    image: <vLLM or Ollama or Model Runner>: pinned-digest
```

Ladybug is embedded in the `glyphon` container — it is a library, not a
microservice. The dev compose stack runs the **dockerized embedder** by default
so we test the real containerized path without a hosted inference bill
([embeddings.md](embeddings.md), [decisions.md](decisions.md) D17).

## 6. Distribution: Docker MCP Catalog/Toolkit

Submit via PR to the Docker MCP Registry; Docker builds, signs, and SBOMs the
image. Constraints that become design requirements:
- **1 CPU / 2 GB RAM per tool container** — the engine + embedded Ladybug graph
  fit; the semantic layer adds a Qdrant container + hosted embeddings (a local
  Ollama barely fits, hence hosted is the catalog default).
- **Explicit filesystem mounts** — the repo is mounted by user choice.
- **Transport** — MCP streamable-HTTP/SSE alongside stdio.
- Teams can import custom catalogs (an enterprise blade; [product.md](product.md)).

## 7. Related

- [architecture.md](architecture.md) — runtime and core deps.
- [embeddings.md](embeddings.md) — embedder container and hosted service.
- [product.md](product.md) — distribution channels and blades.
- [decisions.md](decisions.md) — D6 (Nix image), D7 (compose), D8 (pinning),
  D9 (dependency policy), D16 (channels), D17 (dev embedder).
