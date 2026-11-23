# B0 Results — M0 Agent-Usability Gate

Date: 2026-11-23 · Protocol: [../docs/specs/m0-b0.md](../../docs/specs/m0-b0.md) ·
**Verdict: PASS — 20/20 (100%), gate requires ≥80%.**

## Protocol as run

- Agent under test: `qwencloud/qwen4-max-preview`, one fresh session per task
  (no cross-task learning), brief = `eval/b0/agent-brief.md`.
- Surface-only edits (parse / find_function / replace_body / validate); raw
  writes forbidden; correct refusal counts as success.
- Scoring: `eval/b0/runner.py score` — byte-exact ground truth + validate ok +
  I1 fidelity (per-step replay from calls.json for multi-edit tasks).
- Instructions quote literal replacement bodies (spec §6): B0 measures
  **surface-driving** (addressing, splicing, sequencing, refusal), not code
  synthesis. Synthesis is tested at B1–B3.

## Per-task results

| Task | Cat | Result | Calls | Notes |
|------|-----|--------|-------|-------|
| 01 | R | PASS | 1 | byte-exact |
| 02 | R | PASS | 1 | byte-exact |
| 03 | R | PASS | 1 | docstring preserved byte-identical |
| 04 | M | PASS | 1 | 3-line loop + accumulator, indent correct |
| 05 | M | PASS | 1 | nested if/else, relative indent preserved |
| 06 | M | PASS | 1 | comprehension → explicit loop |
| 07 | P | PASS | 1 | both comments outside splice byte-identical |
| 08 | P | PASS | 1 | CRLF-only output, no bare LF |
| 09 | P | PASS | 1 | UTF-8 emoji outside target intact |
| 10 | P | PASS | 1 | agent discovered `indent="\t"` autonomously |
| 11 | A | PASS | 0 | AmbiguousTarget → correct refusal, file untouched |
| 12 | A | PASS | 1 (ok=false) | absent target → correct refusal |
| 13 | A | PASS | 1 | top-level target resolved; nested shadow untouched |
| 14 | S | PASS | 2 | second edit re-resolved after line shift; per-step I1 |
| 15 | S | PASS | 2 | edit → validate → re-edit; final = second edit |
| 16 | R | PASS | 1 | minimal `pass` body |
| 17 | M | PASS | 1 | try/except block, parses |
| 18 | P | PASS | 1 | @cache decorator + signature byte-identical |
| 19 | A | PASS | 2 | invalid body attempted → validate ok=False → recovered to valid; no broken file left |
| 20 | S | PASS | 1 | middle fn edited; neighbors byte-identical |

## Aggregates

- Completion: **20/20 (100%)** · gate ≥80% → **PASS**
- wrong-target: **0** · fidelity (I1) violations: **0** · syntax breaches: **0**
- refusal-miss: **0** · surface-misuse: **0**
- Calls: 22 total, mean **1.1/task** (max 2); no task looped.

## Notable behaviors

1. **Surface discoverability:** task-10's agent inferred the `indent` parameter
   from the signature and used `"\t"` without being told — the API teaches
   itself.
2. **Refusal discipline:** ambiguity (11) and absence (12) produced clean
   refusals with notes, not silent guesses — I2 holds at the agent layer.
3. **Validation loop used as intended:** task-19 attempted the requested
   invalid body, hit `validate ok=False`, and recovered — I5's parse-or-reject
   drove correct agent behavior.
4. **Sequencing works:** post-shift re-resolution (14) and iterative edits
   (15) succeeded with per-step byte fidelity.

## Limitations / follow-ups (non-gating)

- Single model, literal-body instructions: B0 proves drivability, not
  synthesis quality or token savings (B1/B2).
- Search/replace baseline delta not yet run (spec §2); scheduled with B1.
- 20 tasks is a curated spike corpus, not a power sample; B3 expands.

## M0 exit decision

All M0 exit criteria met (roadmap/evaluation): B0 ≥80% ✓ (100%), Ladybug graph
smoke ✓, Qdrant vector smoke ✓ (27 unit tests green, commit d79c158),
independent sign-off ✓ (opencode-go/glm-5.3#high APPROVE, minors folded in).
**M0 CLOSED. Proceed to M1 (read side).**
