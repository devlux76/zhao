# Glyphon — Evaluation

Status: draft v0.1 · How we know the thesis is right, and what "done" means
per milestone.

## 1. Hypotheses

- **H1 — Reliability.** Structural addressing eliminates the edit-apply
  failure class of text search/replace (no-match, multi-match, stale context).
  Target: <1% apply failures vs a typical 5–15% for text baselines.
- **H2 — Context efficiency.** Outline-first navigation + zoom costs fewer
  context tokens than full-file reads for the same completed tasks.
  Target: ≥40% reduction in read-side tokens on multi-file tasks.
- **H3 — End-to-end quality.** With a fixed agent model, Glyphon's surface
  yields ≥ parity task success vs text editing, and strictly better success
  on rename/refactor-heavy tasks (graph-checked cross-file edits).
- **H4 — Fidelity.** Edits preserve all bytes outside splice ranges,
  including comments, formatting, and line endings. Target: 100% (property).

## 2. Benchmarks

### B1 — Apply-reliability suite (synthetic, M1 exit gate)
- ~300 curated edit tasks across 5+ permissive-licensed repos (Python, TS):
  body replacements, inserts, deletes, renames, partial-expression edits,
  edits near ambiguous names, edits after prior edits shifted lines.
- Each task: ground-truth post-image + check command.
- Metrics: apply-failure rate, wrong-target rate, byte-fidelity violations,
  syntax-rejection rate (should be ~0 for valid ground-truth snippets).
- Baselines: (a) exact search/replace with uniqueness discipline,
  (b) line-number edits, (c) full-file rewrite.

### B2 — Token-efficiency (M2 exit gate)
- Same tasks as B1 plus 20 multi-file feature tasks; fixed agent model;
  measure read-side tokens, write-side tokens, total tokens to completion.
- Compare: Glyphon surface vs full-file-read + search/replace vs
  symbol-only editing without the graph (ablation: what does the graph buy?).

### B3 — End-to-end tasks (M3 exit gate)
- SWE-bench-lite subset (license-clean instances) + a refactor suite
  (rename-with-callers, extract-function, signature-change propagation).
- Fixed model, fixed prompt scaffold, N runs per task; report pass@1 of the
  repo's own tests, tokens, wall time.
- Baselines: same agent with text tools; same agent with symbol tools but no
  impact/uses (graph ablation).

### B4 — Fidelity properties (continuous, from M1)
- Property tests (Hypothesis): random valid programs × random valid splice
  sets ⇒ assert byte-identity outside ranges, parse-clean results, comment
  preservation, CRLF preservation, UTF-8 integrity.
- Round-trip: parse → index → resolve every symbol → re-read ranges ⇒
  ranges always match live tree (index freshness, I7).

### B5 — Index performance (continuous)
- Cold index and incremental re-index time on repos of 1k / 10k / 100k files;
  query latency p50/p95 for where/uses/impact. Targets: cold index ≥ 500
  files/s/core; incremental single-file update < 50 ms; queries < 100 ms p95
  on 10k-file repos.

## 3. Metrics definitions

- **Apply failure:** tool returned an error for a task whose ground-truth
  edit is expressible in the surface (excludes genuinely ambiguous tasks,
  which are scored separately as "correct refusal").
- **Correct refusal:** ambiguous/uncertain input correctly rejected with
  actionable candidates. Counted as success, not failure — I2 is a feature.
- **Read-side tokens:** tokens in tool responses consumed before the first
  write of a task.
- **Fidelity violation:** any byte outside declared splice ranges differs
  from pre-image (excluding the intended replacement).

## 4. Acceptance gates

| Milestone | Gate |
|---|---|
| M0 (read side) | B4 round-trip + B5 targets met; where/uses/impact correct on a hand-verified fixture repo (≥95% ref resolution on Python, ≥90% on TS, remainder explicitly flagged unresolved). |
| M1 (single-file writes) | B1: <1% apply failure, 0 fidelity violations, 0 silent wrong-targets; B4 green. |
| M2 (cross-file + servers) | B1 rename subset: 100% of resolved sites updated, 0 missed callers on fixture repo; B2 ≥40% read-token reduction; MCP + HTTP parity tests. |
| M3 (trails + eval publish) | B3: ≥ parity overall, ≥+10 pts on refactor suite vs text baseline; results published with methodology. |

## 5. Dataset hygiene

- Benchmark repos: permissive licenses only (MIT/BSD/Apache); record license
  per instance; no copyleft code in shipped fixtures.
- No private/internal code in any published benchmark or fixture.
- Contamination note: SWE-bench instances may be in model pretraining; report
  refactor-suite results (novel, generated) as the primary generalization
  evidence, SWE-bench as secondary.
- All fixtures versioned in-repo under `bench/` with ground-truth post-images
  and check commands; deterministic, hermetic runs (no network).
