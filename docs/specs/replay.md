# Zhao Replay — Tool-Use Training Traces & Commit-Replay Evaluation

Status: draft v0.1 (design, not yet scheduled) · Related:
[evaluation.md](../evaluation.md), [tool-surface.md](../tool-surface.md),
[language-packs.md](../language-packs.md).

## 0. Summary

Replay takes real commits from real repositories and re-performs each change
through the Zhao MCP surface, step by step, against a checkout of the parent
commit. One engine produces two outputs:

1. **Training traces** (primary, §1–§6): verified, tool-correct agent
   trajectories that users turn into a LoRA (or other PEFT adapter) for their
   preferred coding model, so smaller models actually use Zhao and use it
   competently.
2. **Pack evaluation** (§7–§8): per-language structural coverage, resolution
   accuracy and model-in-the-loop scores on real-world code.

The two share the hunk→operation planner and executor; evaluation is the
training-data pipeline with a scorer attached instead of an exporter.

---

## 1. Problem: small models don't use the tool

v1 experience: the smaller the model, the less likely it is to call Zhao at
all, and the less competently it does when it does. We cannot tune and ship
an adapter for every model. We can ship the **tools and recipe** so a user
produces one for theirs, from public repos or from their own code.

Failure modes the corpus must target (v1 observation for the first; the rest
are hypotheses to confirm in the R2 baseline, §10):

| # | Failure mode | Trace feature that addresses it |
|---|---|---|
| F1 | Never calls Zhao; edits with built-in text tools or prints code | Every edit task is solved via Zhao calls only |
| F2 | Calls Zhao but feeds line numbers, diffs, or whole files | Targets are always `path` + `name_path`; code snippets only |
| F3 | Edits blind (no navigation) | Plan-derived navigation precedes every edit (§3.3) |
| F4 | Skips preview, or previews and never applies | `apply=false` → read preview → `apply=true` |
| F5 | Gives up or flails on the first structured refusal | Happy path only: navigation supplies what avoids the refusal in the first place (§3.4) |
| F6 | Uses `text_edit` for everything | `text_edit` only where structural ops cannot express the hunk |
| F7 | Malformed tool-call arguments | Exact live schemas; exporter uses the model's own chat template (§5) |
| F8 | Renames by hand, file by file | Graph rename with `uses`/`impact` first |

## 2. Principles

- **Every tool result in a trace is real.** Calls are executed against a real
  Zhao server on a real checkout; responses are recorded, never authored.
- **Happy path only.** No trace contains a model mistake, even one followed
  by a recovery. Small models trained on mistake→recovery learn to make the
  mistake first, then recover; they do not learn to recover. Mistakes found
  in any source are removed and the trace rewritten as if they never
  happened (§3.4, §4.1). Garbage in, garbage out.
- **No Claude-authored dataset content.** Anthropic's terms rule out using
  Claude outputs, or traces of real Claude sessions, to train other models.
  Claude may *select, rank and label* traces produced by other means (§4.1);
  no text, tool call or rationale written by Claude enters a dataset, and no
  Claude session is recorded as a trace. Every trace records the
  provenance of every assistant turn.
- **Only verified traces ship.** A trace is kept only if its final tree
  passes the acceptance checks in §3.5.
- **Regenerate, don't patch.** Traces record the tool surface version (`SURFACE`),
  Zhao version and pack versions. When the surface changes, re-run the
  generator; the dataset is a build product of (manifest, Zhao version).
- **Core stays lean.** Replay ships as a separate optional distribution
  (`zhao-replay`) against the public `zhao.sdk` / MCP surface. Core gains no
  training or git-mining dependencies.
- **User data stays local.** Generating from a private repo runs entirely on
  the user's machine; nothing is uploaded.

## 3. Trace generation pipeline

```
manifest ─► select commits ─► plan (hunk → ops) ─► execute via MCP ─► verify ─► annotate ─► canonical JSONL
                                   ▲                    │
                                   └── navigation synthesis
```

### 3.1 Commit selection

Per repo (from the manifest, §6.1, or a user-supplied local path):

- Non-merge commits whose diff touches source in a language with an installed
  pack; exclude vendored, generated and lockfile paths.
- Size window: default 5–300 changed source lines; configurable.
- Exclude docs-only, CI-only, formatting-only (AST-equivalent pre/post) and
  version-bump commits.
- Prefer commits that also change tests (behavioural oracle for §7 Tier C).
- Stratify so cross-file changes (signature changes, renames, moves) are
  over-represented relative to their natural frequency; F8 needs them.
- Record commit date (contamination analysis for evaluation, §8).

### 3.2 Planner: hunk → operation

Parse pre- and post-image with the pack; map each changed region to the
innermost enclosing symbol(s) in the pre-image (by `name_path`). Classify:

| Change shape | Operation(s) |
|---|---|
| Body of existing symbol changed, signature unchanged | `replace_body` |
| Signature (and maybe body) changed | `uses`/`impact` → `replace_body include_signature=true` (+ caller edits) |
| Identifier changed consistently at definition and all resolved uses | `rename` (preview → apply) |
| New symbol | `insert_adjacent` relative to nearest pre-image sibling |
| Removed symbol | `uses` → `delete` |
| New file | `create_file` |
| Multi-site change meant to be atomic | `apply_batch` |
| Comment-only / non-symbol region / unparseable region | `text_edit` (labelled, see §7 coverage) |

Rename detection must be conservative: if Zhao's `rename` preview reports
sites the real commit did not change (or vice versa), fall back to per-site
edits and log the discrepancy as a pack finding (§7 Tier B).

Comments: a comment inside a replaced body travels with the snippet. A
comment change outside any structural target needs `text_edit`. Both are
reproduced from the real commit so the trace is faithful, but comment-only
hunks are tagged so they can be down-weighted or dropped at export.

### 3.3 Navigation synthesis

A trace that only contains edit calls teaches blind editing (F3). Before the
edits, prepend the reads an agent would need, derived from the plan:

- `activate_repo` (once per episode), then `where` or `outline` to locate each
  target, `inspect` for each symbol to be replaced.
- `uses`/`impact` before any signature change, `delete` or `rename`.
- `search` when the plan touches many structurally similar sites.

Rules: reads are budgeted (realistic `budget`, follow cursors only when
needed); no read whose result the trace never uses; order varied within
valid constraints (seeded) so the model doesn't memorise a fixed script.

### 3.4 Error-free by construction

Traces show no failed calls. Instead, the happy path carries the step that
makes the error impossible, so the model learns the habit rather than the
detour:

| Error a model would hit | Happy-path habit in the trace |
|---|---|
| `ambiguous_target` | navigation returns the full `name_path`; the edit uses it |
| `unknown_target` | the target comes from a `where`/`outline` result, never from memory |
| `stale_revision` | `inspect` immediately before the edit, pinning that revision |
| `syntax_rejected` | preview (`apply=false`), confirm `parse: clean`, then apply |
| `scope_uncertain` | `uses` before `rename`; per-site edits where the pack is unsure |
| `overlap_conflict` | one `apply_batch` per non-overlapping edit set |

**Tool reports are not mistakes.** Some structured responses are the tool
doing its job on the happy path and stay in traces: a `delete` preview
listing dependents, a `rename` preview with uncertain sites, `truncated:
true` with a cursor. The test: would a competent agent have avoided the
response with information it already had? If yes, it's a mistake and is
cleaned; if no, it's information and stays.

Error recovery is still *measured* (§9) and can be revisited as an ablation
(e.g. loss-masked mistake turns), but it is not in the default dataset.

### 3.5 Verification (gate for inclusion)

1. **Fidelity (strict):** every byte outside declared splice ranges is
   identical to the pre-image. Any violation is a Zhao bug: file it, drop
   the trace.
2. **Equivalence to the real commit (normalised):** the final tree's
   changed files are AST-equivalent to the real post-image after stripping
   comments and normalising whitespace/formatting. Byte-exact match is
   *not* required.
3. **Parse/check clean:** `diagnostics` clean; `check` passes where the pack
   has a container check.
4. **Optional behavioural check:** where the repo's tests run in a
   container, the commit's own tests pass.

### 3.6 Annotation: the assistant's words

Tool calls alone are not a trajectory; the assistant also says why. Two
options, both recorded with provenance:

- **Template** (deterministic, default): short, plain rationales from the
  plan ("`parse_frame` has 3 callers; checking impact before changing its
  signature").
- **Teacher** (optional): an open-weight model whose licence permits use of
  its outputs for training writes brief rationale for a fixed trace. Never
  Claude (§2). It may not add, remove or alter any tool call; output is
  validated against the trace and rejected otherwise.

The **user turn** is the task statement: a *directed* variant (names the
symbols) and a *behavioural* variant (describes the problem, from the linked
issue/PR where available). Statements are checked for answer leakage (no
verbatim code from the post-image).

## 4. Data mix

| Source | Content | Role |
|---|---|---|
| S1 Replay | §3 synthetic, verified traces | Coverage, correctness, volume |
| S2 Teacher runs | Tier C (§7) runs by open-weight models whose licences permit training on their outputs, cleaned (§4.1) and passing every gate | Natural reasoning and exploration |
| S3 Drills | Short single-call examples per tool and argument shape | Fixes F2/F7 cheaply |
| S4 Preference pairs (stage 2) | Chosen: Zhao trajectory · Rejected: same task via line-number/text edits, or skipped preview | DPO/ORPO after SFT if SFT alone doesn't move F1/F6; rejected examples are contrasted, never imitated |

Starting ratio is an open question (§11); the exporter takes weights.

### 4.1 Selecting and cleaning S2 traces

Raw runs from teacher models (e.g. DeepSeek; check each model's licence)
contain mistakes, dead ends and redundant reads. Pipeline:

1. **Select.** A judge ranks and labels runs: task solved, Zhao used
   throughout, quality of reasoning. Claude may act as judge here; its
   output is labels and scores only, stored as metadata, never as dataset
   text.
2. **Label segments.** The judge (or deterministic rules where possible)
   marks each turn: necessary step, harmless exploration, redundant read,
   mistake, recovery from a mistake.
3. **Clean.** Drop mistake and recovery turns and redundant reads. Where a
   later step depended on information from a dropped turn, move the
   happy-path habit (§3.4) into its place. Rationale text is kept from the
   teacher (trimmed) or replaced by templates; it is never rewritten by
   Claude.
4. **Re-execute.** Replay the cleaned call sequence against a fresh checkout
   so every tool result, revision and handle is real again (§2). Keep only
   if it passes §3.5 and contains no failed call.

### 4.2 Teacher sources: diversity and provenance

S2 runs come from a **diverse mix** of models, so the cleaned dataset does
not inherit one model's habits or phrasing. The free models on OpenCode are
the default pool, alongside open-weight models with known licences.

Safeguards, because a stealth model's identity and terms can change after
the fact:

- **Per-turn provenance.** Every teacher turn records provider, model ID
  as served, date, and the provider terms in force at that date.
- **Purge by source.** `zhao-replay purge --model <id>` removes every trace
  (and derived export) containing that model's turns, so a source can be
  dropped if a stealth model is later revealed under terms that forbid
  this use.
- **Public code only on free/stealth endpoints.** Free-tier and stealth
  providers may keep prompts and outputs to improve their services. Only
  manifest (public) repos are sent to them, never a user's private repo.
- **Diversity check.** Report the share of the cleaned dataset per model
  family; cap any single source (default 30%).
- **Release gate.** Before publishing a dataset or adapter, re-check the
  terms of every source in its provenance.

## 5. Formats and export

**Canonical trace (JSONL, one episode per line):**

```json
{
  "id": "py/<repo>/<sha>/v1",
  "meta": {"language": "python", "repo": "<url>", "commit": "<sha>", "parent": "<sha>",
           "license": "<spdx>", "surface": 1, "zhao": "<ver>", "packs": {"python": "<ver>"},
           "statement_variant": "behavioural", "source": "S1",
           "provenance": {"assistant_turns": "template"},
           "split": "train", "verify": {"fidelity": true, "ast_equivalent": true, "check": "pass"}},
  "tools": [ /* exact MCP tool schemas captured from the live server */ ],
  "messages": [
    {"role": "system", "content": "<Zhao server instructions + harness preamble>"},
    {"role": "user", "content": "<task statement>"},
    {"role": "assistant", "content": "<rationale>", "tool_calls": [{"name": "where", "arguments": {...}}]},
    {"role": "tool", "name": "where", "content": "<recorded result>"}
  ]
}
```

**Exporter:** `zhao-replay export --tokenizer <hf-model-id-or-path>` renders
episodes through the target model's **own** chat template
(`apply_chat_template(messages, tools=...)`); we never hand-write per-model
templates. Output: tokenised or templated JSONL with an assistant-only loss
mask (tool results and user turns masked). Over-length episodes are dropped,
not truncated mid-call; the drop count is reported.

**Reference recipe:** a documented LoRA SFT config for a common open-source
trainer, with suggested defaults and the eval command (§9). Adapters are the
user's; we ship the recipe, not weights (we may publish reference adapters
later; see §6.2).

## 6. Corpus sources and licensing

### 6.1 Manifest

The repo stores a manifest, not code: per language, a list of
`{url, commit_range, license (SPDX), test_command?, image?, split}`.
Repos are chosen for a spread of styles (library, framework-heavy app, CLI,
metaprogramming-heavy), a size window (~10k–300k LOC of the language) and
runnable tests where possible. Any OSI licence is acceptable for
**referenced** repos: we replay their changes to measure and train our tool;
we do not relicense or vendor their code.

`zhao-replay` also accepts a local path, so users generate traces from their
own repositories (the most valuable data for their adapter).

### 6.2 Generated artefacts

Traces and exported datasets contain verbatim upstream code. They are
build products, not committed to this repository. Before any public release
of a dataset or adapter, review licences per manifest entry (licence is
recorded in every trace's `meta`).

## 7. Evaluation tiers (same engine)

- **Tier A — Deterministic replay (no model).** §3.2–§3.5 without annotation.
  Per pack, report: % of commits fully replayed and verified; **structural
  coverage** (% of hunks expressible with structural ops; `text_edit` share
  split into comment-only vs code); fidelity violations (must be 0); planner
  discrepancies. CI-suitable.
- **Tier B — Resolution accuracy.** At each replayed commit, compare
  `where`/`uses`/`impact` with an independent oracle (the language's
  compiler/language server). Precision/recall per pack; generalises
  `eval/m1_resolution`, `eval/go_resolution`.
- **Tier C — Model in the loop.** Model receives the task statement and the
  parent checkout with Zhao; scored by (1) Zhao gates (apply failures,
  fidelity, wrong-target, fallback rate), (2) behavioural tests from the real
  commit, (3) touched-symbol precision/recall vs the real commit via an
  oracle that does not import Zhao, (4) tokens/calls/time. Always run a
  text-tools baseline with the same model. Reset mode (reset to the real
  parent before each task; keep the Zhao index warm to exercise freshness)
  is primary; chained mode (continue from the model's own state) is a
  separate drift metric.

## 8. Splits and contamination

- Split **by repository**, never by commit: held-out repos per language are
  used only for evaluation.
- Prefer evaluation commits dated after the base model's training cutoff;
  report results by date bucket.
- Teacher runs (S2) are only generated on train-split repos.

## 9. Measuring an adapter

Run Tier C on held-out repos for: base model + text tools, base model + Zhao,
adapter + Zhao. Report per language:

- **Tool adoption** — % of edit tasks where the model edits via Zhao (F1).
- **Structural share** — % of edits via structural ops vs `text_edit` (F6).
- **Navigate-before-edit**, **preview-before-apply** rates (F3, F4).
- **First-attempt success** — % of Zhao calls that succeed without a refusal
  the model could have avoided (the happy-path habits of §3.4 at work).
- **Recovery rate** — % of structured refusals followed by a successful retry (F5).
- Apply-failure rate, fidelity violations, wrong-target edits.
- Task success (behavioural tests), tokens, wall time.

An adapter "works" when tool adoption and recovery rate rise without task
success falling relative to the base model with text tools.

## 10. Milestones

| Id | Scope | Exit |
|---|---|---|
| R0 | Planner + executor + verifier for one pack (Python or Go), one repo | Tier A numbers: replay rate, structural coverage, fidelity = 0 |
| R1 | Navigation synthesis, happy-path habits, template annotation, canonical JSONL | ≥N verified traces across ≥5 repos for that pack (N set at R0) |
| R2 | Exporter + reference recipe; baseline Tier C on one small open model | Base-model failure-mode profile (confirms §1 table); one LoRA trained and measured per §9 |
| R3 | Remaining packs; Tier B; S2 teacher runs with select/clean/re-execute (§4.1) | Per-pack Tier A/B report; mixed-source dataset |
| R4 | S4 preference pairs if SFT plateaus on F1/F6 | Measured delta vs SFT-only |

## 11. Open questions

1. Data volume needed to move tool adoption for a ~10B model: unknown; R2
   measures a curve (e.g. 1k/3k/10k episodes).
2. S1:S2:S3 ratio.
3. Template vs teacher annotation: does rationale quality matter for small
   models, or only call correctness?
4. Whether to include `check: true` gating in traces by default (needs
   container images at generation time).
5. Handling commits that are partially inexpressible: drop, or keep with the
   `text_edit` remainder (teaches honest fallback, risks F6)?
6. Initial repo list per language.
7. Ablation, after the happy-path baseline: does a small share of
   loss-masked mistake turns improve recovery without raising the mistake
   rate? Default stays happy-path only until measured.
