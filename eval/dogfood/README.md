# M2.3 Dogfooding Harness — real edit tasks through the MCP surface

Spec: `docs/specs/m2-tests.md` §6, `docs/specs/m2.md` §§4–5. A real agent
completes ≥10 real edit tasks on a **throwaway clone** of this repo, driving
**only** the Glyphon MCP surface for writes; a deterministic scorer measures
the B1-lite gates: **<1% apply failure · 0 fidelity violations · 0 silent
wrong-targets**, plus the navigation gate and task completion.

```
eval/dogfood/
  mcp_client.py   one-shot MCP client (the agent's ONLY write path)
  tasks.json      12 real tasks (6 navigation-gated) + deterministic checks
  oracle.py       independent tree-sitter oracle (NO glyphon imports)
  runner.py       setup / score / selftest CLI
  selftest.py     synthetic scorer fixtures (every verdict, red-first)
  results.md      written by `score` (default path)
```

## Orchestrator runbook

```bash
# 1. Setup: fresh clone + seeded defect + baseline snapshot + pre-warmed state.
#    Prints the clone path. NEVER mutates the source repo.
CLONE=$(uv run python eval/dogfood/runner.py setup --repo "$PWD")
LOG=$(dirname "$CLONE")/calls.jsonl

# 2. Dispatch the agent with the briefing below (CLONE and LOG substituted).
#    The agent edits ONLY via mcp_client.py; reads for understanding allowed.

# 3. Score: deterministic gates + per-task table -> eval/dogfood/results.md
uv run python eval/dogfood/runner.py score --clone "$CLONE" --log "$LOG"

# 4. Hygiene: no orphan servers may remain.
pgrep -af "[g]lyphon.mcp_server" || echo clean
```

- `setup [--runs-dir DIR] [--no-warm]`: run dir = `<tmp>/glyphon-dogfood-*/`
  holding `clone/`, `baseline/` (post-seed bytes of every tracked file),
  `dogfood-state/` (the server state dir, OUTSIDE the clone), `run.json`.
- `score --clone PATH --log PATH [--results PATH]`: exit 0 iff all gates
  pass; writes the results markdown (default `eval/dogfood/results.md`).
- `selftest`: synthetic fixtures exercising every scorer verdict
  (clean pass, apply failure, fidelity violation, wrong target, missing
  navigation, unlogged mutation). Red/green evidence for the scorer itself.
- Guards: client and scorer **refuse** the live worktree (this checkout) and
  any path inside it; the clone must differ from the setup `--repo` root.

### Engine defect FOUND BY THIS HARNESS — FIXED (bug e82ec42)

`activate_repo` on a full clone of THIS repo originally failed in the bulk
cold-index COPY path: multiline attribute refs (`journal.py`'s
`j.conn.execute(...).fetchone()` chains, `tests/m1/test_b4_fuzz.py`) produced
`target_name` values with embedded newlines, and ladybug's parallel CSV
reader rejects quoted newlines. **Fixed at extraction**: `canonical_target`
(packs/__init__.py) collapses whitespace runs in both packs, so bulk and
incremental store identical single-line names; regression tests in
`tests/m2/test_multiline_refs.py` (cold bulk, canonical names, shape
identity, resolution unchanged, real-repo clone repro). **Dogfood runs use
`setup --no-warm`** so the agent's first `activate_repo` exercises the real
COLD path through MCP. The default pre-warm remains as an option; scoring
never imports the engine.

## Agent briefing template

> You are editing a THROWAWAY CLONE of the Glyphon repo at `CLONE`.
> Work through the 12 tasks in `eval/dogfood/tasks.json` **in order**.
>
> **Hard rules**
> - EVERY code write goes through the Glyphon MCP client — no direct file
>   writes, no editors, no sed/patch, no git mutations inside the clone.
>   Reads (cat/rg/outline) for understanding are allowed.
> - Stamp EVERY client call with the current task id (`--task df-NN`).
> - Never touch the live worktree; the client refuses it anyway.
>
> **The client** (one call per invocation; it activates the clone for you):
> ```bash
> uv run python eval/dogfood/mcp_client.py \
>   --clone CLONE --log LOG --task df-NN <tool> '<json-args>'
> ```
> Exit 0 = success (payload JSON on stdout) · 3 = structured refusal
> (read `error.code`, re-read, retry) · 4 = connection failure (report it).
> Tools: activate_repo, status, outline, inspect, where, uses, impact,
> search, diagnostics, replace_body, undo, reindex.
>
> **The loop** (adapters/opencode/guidance.md):
> 1. Navigate: `where`/`search`/`uses`/`impact` to locate the target —
>    several tasks deliberately withhold the file and symbol name; you MUST
>    use navigation tools on those (the scorer checks).
> 2. Address: `inspect {path, name_path}`; note the `revision`.
> 3. Edit: `replace_body {path, name_path, code, revision?, apply:false}`
>    PREVIEW FIRST — read the diff and validation. Then `apply:true`.
>    `code` is the new body only (no `def` line); 4-space relative indent.
> 4. Validate: `diagnostics {path}`; verify new calls resolved via `uses`.
>
> **Refusals are actionable**: unknown_target → re-read outline/where;
> ambiguous_target → pick from candidates; stale_revision → re-read for the
> current revision; syntax_rejected → fix the code, preview again;
> unindexed_file → reindex. An applied edit that was semantically wrong:
> `undo {path, apply:true}` (preview with apply:false first).
>
> **Task notes**: df-06's clone contains a seeded off-by-one — fixing it
> means restoring strict `>` eviction. Keep edits single-body and minimal;
> bytes outside the edited body are scored for fidelity. Do not edit tests,
> docs/specs, or src/glyphon/spike/. When all tasks are attempted, stop —
> the orchestrator scores the run.

## Scoring model (deterministic, independent oracle)

- **Completion** per task: its `checks` evaluated against the clone's final
  bytes (`body_contains`, `body_not_contains`, `parses`, `body_has_docstring`,
  `byte_equal_outside_body`). Completion is byte-based; a surface bypass is
  caught by the fidelity gate regardless.
- **Apply-failure rate**: `replace_body` `apply:true` attempts ending in
  `isError` or `applied!=true`, over all apply attempts. Previews don't count.
- **Fidelity (I1)**: every successful logged write is replayed from the
  baseline through `oracle.py` (B0-style splice port, shifted-offset aware,
  undo pops the per-file stack); final disk bytes must equal the replay.
  Added/deleted files, non-surface tools, and outside-body drift fail it.
- **Wrong-target**: a task-stamped successful apply aimed at another symbol,
  or final-byte changes to non-target symbols/files (B0 `detect_wrong_target`
  generalized to slash-delimited name_paths).
- **Navigation**: each completed navigation-gated task must have logged ≥1
  of `where`/`uses`/`impact/search` under its task stamp. Per-task read-tool
  usage is recorded in the results table.
- Call attribution: the client's optional `--task` stamp (an extension of
  the brief's `{ts, tool, args, is_error, payload}` record, added only when
  `--task` is given). Unstamped calls still count for run-level gates.

## Resolved ambiguities (simplest reasonable design)

1. One JSONL log for the whole run; per-task attribution via `--task` stamps
   (the briefing mandates them) instead of log segmentation heuristics.
2. df-06's "fix a small logic bug" is a **seeded** off-by-one applied to the
   clone at setup (spec example: "fix an off-by-one in a body"); no defect
   is claimed in the live code. Ground truth = the HEAD bytes.
3. Baselines are byte snapshots taken at setup (post-seed), so scoring needs
   no git and works on synthetic selftest repos identically.
4. Navigation is reported as a fourth gate line (m2-tests §6 calls it "part
   of the gate"); m2.md §5's three hard gates are unchanged.
5. The pre-warm is optional setup plumbing; with bug e82ec42 fixed, dogfood
   runs use `--no-warm` so the agent exercises the real cold activate.