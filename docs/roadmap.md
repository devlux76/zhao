# Zhao — Roadmap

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

### M2 — Write surface + dogfooding
Safe-minimum write hardening: revision handles (stale-edit rejection),
splices + indentation normalization, validation gate (I5), undo journal.
**MCP stdio server** exposing the read side + write tools; surface versioning.
First reference adapter: **OpenCode** (MCP config + tool guidance) — the
engine's own agent runs in it, the easiest harness to test end-to-end.
**Exit: dogfooding** — the agent completes real edit tasks on this repo via
the MCP surface (B1-lite: <1% apply failure, 0 fidelity violations, 0 silent
wrong-targets); B4 green. Integration risk retires before optimization.

### M3 — Cross-file + full write engine
Graph-checked rename, cross-file transactions, scope-uncertainty policy.
Full single-file toolset (insert_adjacent, delete, text_edit, apply_batch),
transactions; streamable-HTTP server. Claude Code / Codex adapters follow,
owned by their harness teams. Optional LSP resolution backend begins.
**Exit:** M3 gate (0 missed callers; B2 tradeoff characterized + published —
structural wins addressing 0.859×, full-body payload 0.891× vs minimal diff,
diff-based carrier filed; transport parity). The ≥40% read-token reduction
target is deferred to M4's live-model B3 study (M3 measured write-instruction
payload only, chars/4 estimate — see eval/b2/results.md).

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

### M6 — Final review meeting: TypeScript port
The last item on the roadmap: a scheduled review meeting deciding whether to
port the engine to TypeScript (the engine itself — not the TS language pack,
which ships in M1). The Python glue is thin and largely re-implementable in
TS; the contracts (I1–I6, tool surface, storage schema) are language-neutral
by design. **Until this meeting, no design choice may foreclose a port.**
**Exit:** go/no-go decision recorded on design merits; if go, a spike-first
plan reusing the B0 corpus against a TS surface.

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

## 4. Language coverage target

This section describes the v1 milestone waves; for v2, the
[rewrite rollout](specs/pack-plugin-split.md#5-rollout-sequence--sdk-freeze-gate)
prioritizes Lean after the core, Python and Elixir gates.

Support at least the **TIOBE top 20** without a core redesign
([language-packs.md §5](language-packs.md): full matrix, risk classes,
waves). The core is language-neutral by construction (pack registry,
free-string graph schema, byte-range splice, parameterized resolver);
coverage is incremental pack work staged post-dogfooding: wave 1 (M3+)
JavaScript/Go/Java/C/C++/C#, wave 2 (M4+) Rust/PHP/R/Swift/Dart/Fortran/SQL,
wave 3 via the optional LSP backend for grammar-poor languages (Visual
Basic, Perl, MATLAB, Delphi, Assembly). Scratch excluded (visual, not text).
Zero-false-positive resolution holds for every pack; a language that forces
a core contract change triggers a design review, not an ad-hoc edit.

## 4. Related

- [evaluation.md](evaluation.md) — the gates that close each milestone.
- [embeddings.md](embeddings.md) — semantic layer (M4) and hosted blade (M5).
- [supply-chain.md](supply-chain.md) — packaging and distribution (M5).
