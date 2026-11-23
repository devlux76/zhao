# Glyphon — Roadmap

Status: draft v0.2 · Milestones, risks, open decisions. Gates:
[evaluation.md](evaluation.md).

## 1. Milestones (spike-first)

### M0 — Thesis spike
~200-line write spike: tree-sitter parse, symbol lookup by query, one
`replace_body` op, reparse validation; driven by a real agent on ~20 curated
tasks (B0). Includes Ladybug (graph) and Qdrant (vector) smoke tests before the
schema is committed.
**Exit:** B0 gate. If the model can't drive the surface, stop and rethink.

### M1 — Read side
Repo skeleton, packaging, config, state dir. Parser pool + Python/TS packs.
Ladybug graph + incremental indexer + freshness (I6). Tools: outline, inspect,
where, uses, impact, search, diagnostics, activate_repo, status.
**Exit:** M1 gate (resolution accuracy, B4/B5).

### M2 — Write engine (single-file)
Resolution, handles/revisions, splices, indentation normalization, transactions,
journal/undo, validation pipeline. Tools: replace_body, insert_adjacent, delete,
text_edit, apply_batch (single-file).
**Exit:** B1 <1% apply failure, 0 fidelity violations; B4 green.

### M3 — Cross-file + servers + first adapter
Graph-checked rename, cross-file transactions, scope-uncertainty policy. MCP
stdio + streamable-HTTP servers; surface versioning. First reference adapter:
**OpenCode**, dogfooded — the engine's own agent runs in it, so it is the
easiest harness to test end-to-end. Claude Code / Codex adapters follow, owned
by their harness teams. Optional LSP resolution backend begins.
**Exit:** M3 gate (0 missed callers, B2 token win, transport parity).

### M4 — Semantic layer + published evidence
Embeddings contract + setup flow + verify + `reembed`, exercised against the
**dockerized embedder**. `trail` (deterministic ranking; optional rerank).
Design-node indexing. Isolated-checkout task-run mode with check gates. B3
evaluation published.
**Exit:** M4 gate. Hosted service NOT yet built.

### M5 — Distribution + hosted blade
Nix-built catalog image + compose packaging; Docker MCP Catalog submission;
adapter SDK + conformance suite; docs site. **Cloudflare hosted embedding
endpoint built here (near the end)** with auth/metering/seat layer; contract
negotiation + one-year sunset mechanics tested.
**Exit:** M5 gate.

### M6 — TypeScript engine exploration (final planning stage)
After M5, explore a **TypeScript implementation of the engine itself** (not
the TS language pack — that ships in M1). Motivation: JS-native harnesses
(opencode, Cursor) could embed the core without a Python runtime; npm is a
second mass-distribution channel beside the Docker catalog. The stage
produces a go/no-go decision, not code: survey the TS ecosystem against the
proven contracts (tree-sitter TS bindings, embedded graph options, Qdrant JS
client, MCP TS SDK), map each Python dependency to its TS counterpart or
flag the gap, and estimate parity cost. If go: a spike-first plan reusing the
B0 corpus against a TS surface — the same thesis gate, proven again before
investment. The Python engine remains the reference implementation; a TS
port must pass the same invariant suite (I1–I6) and benchmark gates.
**Exit:** decision doc (go/no-go + rationale on design merits); if go, a
funded plan with its own milestones.

## 2. Risks

| Risk | Sev | Mitigation |
|---|---|---|
| Model can't drive the surface | high | M0 spike tests this first, before graph investment (B0). |
| Ladybug youth / churn | med | Vectors on Qdrant, Ladybug for graph+FTS only; pin version; repository interface + export/import escape; B5 + smoke test. |
| Scope accuracy (dynamic langs) | high | Conservative resolution + explicit uncertainty; strict refusal; optional LSP backend (M3). |
| Grammar coverage gaps | med | ERROR-node reporting; text_edit escape; per-pack fixtures. |
| Agent mis-use (skip nav, force apply) | med | Tool descriptions encode the loop; actionable refusals; B3 measures real behavior. |
| Embedding endpoint wrong model | med | Verify model id/dims/normalization/contract; refuse, never degrade. |
| Hosted inference cost during dev | med | Dockerized embedder for dev/test; hosted built M5. |
| License contamination | high | Clean-room concepts only; dependency audit gate; permissive fixtures. |

## 3. Open decisions

1. **Task-run isolation:** git worktrees (requires git) vs copy-based (works
   anywhere) — lean worktrees with copy fallback.
2. **Ladybug PyPI name:** `ladybug` vs `ladybugdb` — verify at implementation.
3. **Pricing:** ~$10/seat is a placeholder, to be finalized.

## 4. Related

- [evaluation.md](evaluation.md) — the gates that close each milestone.
- [embeddings.md](embeddings.md) — semantic layer (M4) and hosted blade (M5).
- [supply-chain.md](supply-chain.md) — packaging and distribution (M5).
