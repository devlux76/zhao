# Zhao — Evaluation

Status: draft v0.2 · How we know the thesis is right, and what "done" means per
milestone ([roadmap.md](roadmap.md)).

## 1. Hypotheses

- **H0 — Surface usability.** An untrained frontier model can reliably drive the
  structural edit surface (names + code, no AST). Tested first, in the M0 spike.
- **H1 — Reliability.** Structural addressing eliminates the edit-apply failure
  class of text search/replace. Target: <1% apply failures vs 5–15% typical.
- **H2 — Context efficiency.** Outline-first navigation + zoom costs fewer
  context tokens than full-file reads. Target: ≥40% read-side reduction on
  multi-file tasks.
- **H3 — End-to-end quality.** With a fixed model, Zhao yields ≥ parity task
  success vs text editing, and strictly better on rename/refactor-heavy tasks.
- **H4 — Fidelity.** Edits preserve all bytes outside splice ranges. Target 100%.

## 2. Benchmarks

- **B0 — Spike usability (M0 gate).** ~20 curated edit tasks driven by a real
  agent through a minimal spike (tree-sitter parse, symbol lookup by query, one
  `replace_body`, reparse validation) + a Ladybug engine smoke test
  ([storage.md](storage.md)). Measures whether the model fumbles the surface;
  if it does, no graph investment saves us.
- **B1 — Apply-reliability suite.** ~300 curated tasks across 5+ permissive
  repos (Python, TS): replacements, inserts, deletes, renames, partial
  expressions, ambiguous names, edits after line shifts. Ground-truth post-image
  + check command. Metrics: apply-failure, wrong-target, fidelity violations,
  syntax-rejection. Baselines: search/replace, line-number edits, full rewrite.
- **B2 — Token-efficiency.** B1 tasks + 20 multi-file feature tasks; fixed model;
  read/write/total tokens. Compare Zhao vs full-read+search/replace vs
  symbol-only-no-graph (ablation: what the graph buys).
- **B3 — End-to-end.** SWE-bench-lite subset (license-clean) + a novel refactor
  suite (rename-with-callers, extract-function, signature propagation). Fixed
  model/scaffold, N runs; pass@1 of repo tests, tokens, wall time. Baselines:
  text tools; symbol tools without impact/uses.
- **B4 — Fidelity properties (continuous).** Hypothesis: random valid programs ×
  random valid splice sets ⇒ byte-identity outside ranges, parse-clean, comment
  + CRLF + UTF-8 preservation. Round-trip: parse→index→resolve every symbol⇒
  ranges match live tree (I6).
- **B5 — Index performance (continuous instrumentation; Ladybug graph +
  Qdrant vectors).** Cold + incremental index on 1k/10k/100k-file repos;
  query p50/p95. Reference targets (high-end desktop class): cold ≥500
  files/s/core; incremental single-file <50 ms; where/uses/impact p95
  <100 ms on 10k files; Qdrant vector upsert/search benchmarked separately.
  **On the dev machine (older laptop) B5 characterizes, not gates:** record
  what performance looks like here; absolute targets are aspirations for
  reference hardware. Performance optimization is gated AFTER dogfooding
  (M2), against holistic profiles of the real integrated workload — knock
  down where time is actually spent, not isolated micro-targets.

## 3. Metrics definitions

- **Apply failure:** error for a task whose ground-truth edit is expressible
  (excludes genuinely ambiguous tasks, scored as "correct refusal").
- **Correct refusal:** ambiguous/uncertain input correctly rejected with
  actionable candidates — a success (I2 is a feature).
- **Read-side tokens:** tool-response tokens consumed before the first write.
- **Fidelity violation:** any byte outside declared splice ranges differs from
  pre-image (excluding the intended replacement).

## 4. Acceptance gates

| Milestone | Gate |
|---|---|
| M0 (spike) | B0: agent completes ≥80% of spike tasks via the surface; Ladybug graph smoke test (CRUD + bounded BFS) and Qdrant vector smoke test (upsert/search) pass. |
| M1 (read side) | B4 round-trip + B5 targets; where/uses/impact ≥95% ref resolution Python, ≥90% TS on fixtures, remainder flagged unresolved. |
| M2 (write surface + dogfooding) | Agent completes real edit tasks via MCP on this repo: B1-lite <1% apply failure, 0 fidelity violations, 0 silent wrong-targets; B4 green. |
| M3 (cross-file + servers) | B1 rename subset: 100% resolved sites updated, 0 missed callers on fixtures; B2 tradeoff characterized + published (structural addressing 0.859×, full-body payload 0.891× vs minimal diff; chars/4 estimate, WRITE side only — eval/b2/results.md); MCP stdio + streamable-HTTP parity. The ≥40% read-token reduction (H2) is DEFERRED to M4's live-model B3 study (owner: M4). |
| M4 (semantic + eval) | B3 ≥ parity overall, ≥+10 pts refactor suite vs text baseline; embeddings setup/verify/reembed exercised against dockerized embedder; results published. |
| M5 (distribution + hosted) | Catalog image passes Toolkit constraints; hosted endpoint auth/metering/seat verified; contract-version negotiation + sunset tested. |

## 5. Dataset hygiene

Fixtures vendored into this repository: permissive (MIT/BSD/Apache) or our
own; no copyleft in shipped fixtures; no private/internal code published.
Repositories only *referenced* by manifest (url + pinned commit, fetched at
run time, e.g. commit replay — [pack-plugin-split.md §7](specs/pack-plugin-split.md#7-deferred-commit-replay--pack-evaluation--tool-use-training-corpus)) may carry
any OSI licence; we replay their changes, we don't relicense or vendor them.
License recorded per instance either way. Fixtures
versioned under `bench/` with ground-truth post-images + check commands;
hermetic, deterministic, no network. Contamination note: SWE-bench may be in
pretraining — report the novel refactor suite as primary generalization
evidence, SWE-bench secondary.

## 6. Related

- [roadmap.md](roadmap.md) — milestones these gates close.
- [storage.md](storage.md) — B5 targets Ladybug.
- [edit-engine.md](edit-engine.md) — B4 properties test the invariants.
- [embeddings.md](embeddings.md) — M4/M5 embedding gates.
