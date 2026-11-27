# Zhao — Progress Log

Living checkpoint of the build. Updated at least hourly. Public-safe (no
private strategy or identifying details). Milestones: [roadmap.md](roadmap.md);
gates: [evaluation.md](evaluation.md).

## Current focus: Zhao rebrand → wave-1 language packs

Dogfooding-first: get the engine usable end-to-end from OpenCode, then
optimize performance holistically against the real integrated workload.
Performance numbers on the dev machine are characterization, not gates.

Adapters: OpenCode (`adapters/opencode`) and Claude Code plugin (`adapters/claude-code`, skill + marketplace; 6 adapter tests).

## Milestone status

| Milestone | Status | Evidence |
|---|---|---|
| Design set | done | 11 docs, decisions on merits |
| M0 thesis spike | done | B0 agent gate 20/20 (100%); `eval/b0/results.md` |
| M1 read side | done | 175 tests; resolution 100%/100%; B4 green; B5 cold+queries pass, incremental documented deviation; `eval/b5/`, `eval/m1_resolution/` |
| M2 write surface + MCP + dogfooding | **done** | 243 tests; dogfood 12/12 all gates; independent exit review APPROVE; merged to main |
| M3 cross-file + full write engine | **done** | 381 tests; rename 0-missed-callers; resolution 100/100; HTTP parity (17 tools); dogfood 7/7; exit review approved; merged to main |
| Post-M3 hardening + abstraction | **done** | scorer evasions + journal quarantine closed (issue #7); language-pack abstraction + Go validation done (411 tests, issue #4 closed); Zhao supports Python/TS/Go |
| Zhao rebrand (Glyphon → Zhao) | **done** | bug 535fe11; `src/zhao/`, `zhao-mcp`, `ZHAO_STATE_DIR` (+ legacy fallbacks), adapter/MCP registration, full sweep, brand assets; rebrand tests 8/8 |
| Zhao Observatory stress test | deferred | issue #8: spec placed (stresstest/SPEC.md); FINAL shakedown when product ready — operator has another model build a flawed codebase, then Zhao must understand/fix it without breaking |

## Evening checkpoint (2026-11-24)

Operator stood down for the evening (system updates + reboot pending). All
work committed and pushed (main + m0); resumption note at
~/.local/share/planner/HANDOFF.md. Next: Zhao rebrand, wave-1 language packs,
a messy-code robustness pass, then M4/M5 — building toward the Observatory
shakedown (understand and repair a complex, flawed, 12-language codebase
without Zhao breaking). ~15% of monthly quota used to reach this point.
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
- Design pin: Zhao is **graph + resolution + structural editing**, not
  AST editing alone. Every write/undo/reindex runs the same incremental
  indexer and conservative resolution engine as the read side; an applied
  edit must produce resolved use-edges, and the MCP surface exposes the
  full navigation intelligence (where/uses/impact/search/diagnostics).
  Pinned by an end-to-end test and by the dogfooding gate (tasks must
  exercise navigation, not just splices).
- **M2.2 done:** MCP stdio server (surface:1, 12 tools) + OpenCode reference
  adapter; 238 tests green. SDK drift caught and documented: mcp 2.x renamed
  FastMCP→MCPServer, and its tool wrapper re-wraps raised errors — the wire
  contract is honored via direct CallToolResult returns (probed, in spec).
- **Language coverage target added:** TIOBE top 20 without core redesign
  (language-packs.md §5 matrix + waves; roadmap §4). Core verified
  language-neutral; coverage is staged pack work post-dogfooding.
- **M2.3 dogfooding harness built and verified** (12 real tasks, 6
  navigation-gated; independent tree-sitter scorer; selftest green). It
  immediately found a real engine defect: the bulk cold-index path failed
  on multiline attribute references (CSV quoted-newline limitation).
  **Fixed and verified** (canonical single-line ref targets at extraction;
  243 tests green; cold activation of a full clone now works through MCP).
  The dogfood run is live on a throwaway clone, exercising the real cold
  path — agent edits via the MCP surface only, deterministic scoring next.
- **M2.3 dogfooding PASSED: 12/12 real tasks, all gates green** (0% apply
  failure, 0 fidelity violations, 0 wrong-targets, navigation used on every
  gated task). The run surfaced three more engine findings, now filed:
  package-import resolution recall gap (conservative — misses callers, never
  guesses; the top priority for M3), store-lock contention under concurrent
  clients, and a blank-line whitespace artifact in splices. A scorer
  false-positive (method edits change the enclosing class's bytes) was fixed
  red→green with regression guards. Independent exit review in flight.
- **Rebrand: Glyphon → Zhao** (issue #5, trademark priority).
  Brand bible captured (docs/brand.md): *"Get a grip on your code."* —
  mission ZERO HALLUCINATIONS OR ACCIDENTAL OPERATIONS. Post-M3 rename
  sprint landed: package `zhao`, `src/zhao/`, `zhao-mcp`, MCP registration
  `zhao`, `ZHAO_STATE_DIR` (legacy `GLYPHON_*` env fallbacks), full
  tests/eval/docs/adapter sweep. Contracts unchanged; brand assets in
  `brand_bible/`.
- **Personal adoption achieved:** Zhao registered as an MCP server in
  OpenCode and hot-loaded without a restart; the orchestrator now edits
  through its own surface (first real self-edit applied, journaled, and
  validated). An independent code review (issue #4) surfaced four
  findings — preview-to-apply race, crash recovery, permission preservation,
  and language-branch abstraction. The first three are being remediated
  red-first BEFORE cross-file rename lands; the abstraction refactor
  follows rename/HTTP and precedes language expansion.
- **M2 CLOSED — exit review APPROVE** (independent, all evidence reproduced:
  243 tests, selftest, re-score byte-identical, cold index, log audit).
  Review complaints reconciled before merge: mandatory task-stamp attribution
  gate (red→green, two new guards), `mcp>=2.3,<3` pin, activation calls now
  logged. One review sub-claim (journal layout) was empirically re-checked
  and corrected on the bug. M3 queue: package-import resolution recall
  (top — required before the rename gate), lock contention, splice
  blank-line polish, journal hygiene, M1 carryovers.
- **Halt lifted.** The Trailblazer subagent-grounding report closed as a
  misdiagnosis (verified in the server log): the grounding hook fires for
  child sessions too; early workers saw the honest "repo not watched"
  fallback until the worktree was watched, after which children receive
  real trails. No plugin fix or restart was needed. Lesson: grounding is
  verified via the server's `grounding:` log lines — blocks are never
  persisted. **M2.3 dogfooding now in progress.**

## Known carryovers (filed as issues/bugs)

- search() FTS token normalization (capitalized/digit names) — folded into M2.1.
- Incremental resolution staleness on module-mapping shadowing — CLOSED (c1dcd41, M3).
- TS default-export named-import false resolution; TS recall gaps — CLOSED (ae74488/fb814aa, M3.5).
- Diff-based `replace_file` for incremental performance — M4 (post-M3 holistic perf; closes the B2 full-body payload gap).
- Scorer tightening (M3 exit review #2/#3): batch text_edit target-body check + ancestor-delta confinement — before the next dogfood wave.
- Insert blank-line prefix (2b74ace, low); language-pack abstraction refactor (3f80bdc, before TIOBE wave-1); Zhao rebrand (535fe11, post-M3).
