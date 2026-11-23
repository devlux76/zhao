# Glyphon — Progress Log

Living checkpoint of the build. Updated at least hourly. Public-safe (no
private strategy or identifying details). Milestones: [roadmap.md](roadmap.md);
gates: [evaluation.md](evaluation.md).

## Current focus: M2 — write surface + MCP + dogfooding

Dogfooding-first: get the engine usable end-to-end from OpenCode, then
optimize performance holistically against the real integrated workload.
Performance numbers on the dev machine are characterization, not gates.

## Milestone status

| Milestone | Status | Evidence |
|---|---|---|
| Design set | done | 11 docs, decisions on merits |
| M0 thesis spike | done | B0 agent gate 20/20 (100%); `eval/b0/results.md` |
| M1 read side | done | 175 tests; resolution 100%/100%; B4 green; B5 cold+queries pass, incremental documented deviation; `eval/b5/`, `eval/m1_resolution/` |
| M2 write surface + MCP + dogfooding | in progress | M2.1 done (202 tests); M2.2 red committed (36 MCP/adapter tests); server + adapter implementation in flight |
| M3 cross-file + full write engine | pending | |
| M4 semantic layer | pending | |
| M5 distribution + hosted blade | pending | |
| M6 TypeScript-port review meeting | pending (final) | |

## Latest checkpoints

- M1 closed and merged to `main`; exit review approved with the incremental
  performance deviation judged defensible (measured structural floor;
  diff-based replace carried to M2/M3).
- M2 restructured to dogfooding-first: safe-minimum write surface (revision
  gate, validate gate, undo journal) + MCP stdio server + OpenCode adapter;
  exit = real edits on a clone of this repo via the surface.
- M2 specs + `mcp` SDK dependency committed. **M2.1 done:** write API
  (preview/apply, revision gate, ported splice, validate gate), sqlite undo
  journal, and search FTS normalization — 202 tests green (27 new, red-first;
  10 spec ambiguities resolved in `m2.md`). M2.2 (MCP stdio server +
  OpenCode adapter) acceptance tests in flight, red-first.
- Provider note: a worker-model throttle recurred twice; the agreed
  fallback ladder (alternate worker models, spaced single sessions) is
  active and tracked in issue #1. No work lost; red tests safe in git.
- Design pin: Glyphon is **graph + resolution + structural editing**, not
  AST editing alone. Every write/undo/reindex runs the same incremental
  indexer and conservative resolution engine as the read side; an applied
  edit must produce resolved use-edges, and the MCP surface exposes the
  full navigation intelligence (where/uses/impact/search/diagnostics).
  Pinned by an end-to-end test and by the dogfooding gate (tasks must
  exercise navigation, not just splices).

## Known carryovers (filed as issues/bugs)

- search() FTS token normalization (capitalized/digit names) — folded into M2.1.
- Incremental resolution staleness on module-mapping shadowing — M2/M3.
- TS default-export named-import false resolution; TS recall gaps — pack backlog.
- Diff-based `replace_file` for incremental performance — M2/M3.
