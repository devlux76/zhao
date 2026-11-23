# Glyphon — Roadmap

Status: draft v0.2 · Milestones, risks, open decisions. Gates:
[evaluation.md](evaluation.md). Decision rationale: [decisions.md](decisions.md).

## 1. Milestones (spike-first)

### M0 — Thesis spike
~200-line write spike: tree-sitter parse, symbol lookup by query, one
`replace_body` op, reparse validation; driven by a real agent on ~20 curated
tasks (B0). Includes a Ladybug engine smoke test before the schema is committed.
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
stdio + streamable-HTTP servers; surface versioning. First reference adapter
(OpenCode, dogfooded). Optional LSP resolution backend begins.
**Exit:** M3 gate (0 missed callers, B2 token win, transport parity).

### M4 — Semantic layer + published evidence
Embeddings contract + setup flow + verify + `reembed`, exercised against the
**dockerized embedder** (D17). `trail` (deterministic ranking; optional rerank).
Design-node indexing. Isolated-checkout task-run mode with check gates. B3
evaluation published.
**Exit:** M4 gate. Hosted service NOT yet built.

### M5 — Distribution + hosted blade
Nix-built catalog image + compose packaging; Docker MCP Catalog submission;
adapter SDK + conformance suite; docs site. **Cloudflare hosted embedding
endpoint built here (near the end)** with auth/metering/seat layer; contract
negotiation + one-year sunset mechanics tested.
**Exit:** M5 gate.

## 2. Risks

| Risk | Sev | Mitigation |
|---|---|---|
| Model can't drive the surface | high | M0 spike tests this first, before graph investment (B0). |
| Ladybug youth / churn | med | Pin version; repository interface + export/import escape; B5 + smoke test. |
| Scope accuracy (dynamic langs) | high | Conservative resolution + explicit uncertainty; strict refusal; optional LSP backend (M3). |
| Grammar coverage gaps | med | ERROR-node reporting; text_edit escape; per-pack fixtures. |
| Agent mis-use (skip nav, force apply) | med | Tool descriptions encode the loop; actionable refusals; B3 measures real behavior. |
| Embedding endpoint wrong model | med | Verify model id/dims/normalization/contract; refuse, never degrade. |
| Hosted inference cost during dev | med | Dockerized embedder for dev/test; hosted built M5 (D17). |
| License contamination | high | Clean-room concepts only; dependency audit gate; permissive fixtures. |

## 3. Open decisions

1. **HTTP lib:** FastAPI+uvicorn vs stdlib-only (fewer deps, more code).
2. **Task-run isolation:** git worktrees (requires git) vs copy-based (works
   anywhere) — lean worktrees with copy fallback.
3. **Ladybug PyPI name:** `ladybug` vs `ladybugdb` — verify at implementation.
4. **TEI EmbeddingGemma2 support:** v1 confirmed; v2 unverified — confirm before
   recommending TEI for v2.
5. **Pricing:** ~$10/seat is a placeholder; operator's call.

## 4. Related

- [evaluation.md](evaluation.md) — the gates that close each milestone.
- [embeddings.md](embeddings.md) — semantic layer (M4) and hosted blade (M5).
- [supply-chain.md](supply-chain.md) — packaging and distribution (M5).
- [decisions.md](decisions.md) — why the milestones are ordered this way.
