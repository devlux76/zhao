# Dogfood pain points: v1 swarm on #199 work

Running log, kept while Haiku agents built the #199 phases with **Zhao v1** (`main` @ ad801d8)
over one shared `zhao-mcp --http` server. For each item: what happened, whether it **carries
over to v2** (`dev/v2`, checked against the code, not assumed), and a suggested fix. Items that
carry over will be filed as a GitHub issue when the #199 work is done.

Legend: **v2: yes** = still present in v2 · **v2: fixed** · **v2: n/a** = not a Zhao problem.

## Correctness

None so far. Across phase 1 (6 agents, concurrent edits through one server) there was no wrong
edit, no lost write and no spurious refusal.

## Usability

### U1. Body indentation: a first line at column 0 with later lines indented
- **v1:** `replace_body` refuses `syntax_rejected: unexpected indent`. Agents hit this when they
  paste a body copied from the file: the first line loses its indent, the rest keep theirs.
  The tool description says "any common indentation is fine", which doesn't cover this shape. (P1-T3; P3-3 avoided `replace_body` entirely because of it)
- **v2: yes, and worse.** Probed with `tx.replace_body` on the demo pack: code `"a = 2\n    return a"`
  is **accepted** and writes `return a` at 8 spaces instead of 4. `_dedent_keeping_blank` takes
  the common margin over all lines, the col-0 first line makes it empty, so nothing is dedented. A
  pack with strict syntax refuses it, but indentation-insensitive languages get a silently
  mis-formatted body, and indentation-sensitive ones could change block structure.
- **Fix:** dedent with the first line exempt (like `inspect.cleandoc`): compute the margin over
  lines 2..n when line 1 has none. Add a test for this shape.

### U2. Responses too verbose for agents (token cost)
- `outline` returns `id`, `file`, byte ranges, `body_status`, revision data for every symbol;
  agents wanted name_path + kind + signature. Every apply returns the full diff, which grows
  while a file is built up step by step. `inspect` returns `source` and `body` by default. (P1-T1, T2, T4, T5, T6; P2-4; P5-1: `outline` of store.py ~8k tokens; P6-5b grepped `^def` instead)
- **v2: yes.** `nav.outline` returns `_record` with all of `_SYMBOL_KEYS` for each symbol.
  `inspect` has `include_source`/`include_body`, but both default to true. Write results always
  carry `diff`.
- **Fix:** a `detail` / `compact` option (default compact for outline; `diff_lines` cap or
  `diff=false` on apply), keeping full data one flag away.

### U3. No `create_file`; imports can't be added structurally
- **v1:** agents had to make new files outside Zhao, and `insert_adjacent` can't add an import
  (module level is not a symbol), though `text_edit` can. (P1-T1)
- **v2: fixed for `create_file`** (tool exists). Imports: **yes**, still `text_edit` only.
- **Fix:** document `text_edit` as the import path, or add an `add_import` op later.

### U4. `insert_adjacent position=after` makes the caller track the last anchor
- Growing a file means remembering the last inserted name to keep order. (P1-T5)
- A file with no symbols yet (only imports) has no anchor at all, and module-level constants or
  imports can't be placed by `insert_adjacent`; agents fall back to `text_edit` on an import line.
  (P4-3, P5-4, P6-1)
- **v2: yes** (same API).
- **Fix:** allow `position: "end_of_file"` / `"start_of_file"` with no `name_path`.

### U5. A preview doesn't say plainly that nothing was written
- **v1:** `apply_batch` / `insert_adjacent` without `apply` return a normal-looking result (diff,
  `validation.ok: true`) with no explicit `applied: false`; the agent only noticed later that
  nothing changed on disk. (P2-1; again P4-2 and P5-3, who took an `ok: true` diff for a write)
- **v2: fixed.** `tx_commit.commit_plan` previews return `"applied": False` explicitly.
- **Fix (v1 only):** add `applied: false` / `dry_run: true` to preview payloads.

### U6. No small edit inside one symbol
- To change one line inside a function, agents must resend the whole body (`replace_body`) or
  use file-wide `text_edit`, whose `find` must be unique in the whole file. P2-2 built bodies by
  transforming `inspect` output in Python. (P2-2)
- **v2: yes.** `tx.text_edit` is file-scoped; there is no `name_path` scope.
- **Fix:** optional `name_path` on `text_edit` restricting the match to that symbol's byte range
  (uniqueness then only needs to hold inside the symbol).

### U7. `new_unresolved` false positive for nested helper functions
- **v1:** after an edit, `new_unresolved` listed a call to a helper defined *inside* the same
  function (`_copy` nested in `_capture`) as pointing at nothing. Noise that trains agents to
  ignore the warning. (P3-1; P4-3 again: closure params and lambda-captured names)
- **v2: n/a for now.** v2's write results have no `new_unresolved` field. If it is ported, the
  resolver must see function-local definitions.

### U8. Decorators are outside the symbol span for anchoring
- **v1:** `text_edit` anchoring had to target `@dataclass\nclass GraphStore:` because the
  decorator is not part of the class symbol; the agent avoided `replace_body` on decorated
  functions for fear of duplicating the decorator. (P3-1)
- **v1 again (P6-4a):** `replace_body include_signature=true` on a decorated function silently
  dropped the decorator (the agent caught it in the preview diff).
- **v2: to verify.** Spans come from each pack's extractor; needs a conformance test that a
  decorated definition's `start_byte` includes its decorators (or documents that it doesn't), and
  `include_signature` must never drop a decorator it did not show.

### U9. `insert_adjacent` blank-line spacing is undocumented and inconsistent
- **v1:** inserting after the last definition of a file left 2 extra blank lines; agents could not
  tell what separator the tool adds, and fixed spacing by hand with `text_edit`. (P3-2, P3-3)
- **v2: to verify.** v2's `insert_adjacent` spacing comes from `_plan_insert_adjacent_splices`;
  document the rule and test end-of-file insertion. P4-1: leading blank lines in `code` are added on
  top of the tool's own separator (4 blank lines result).

### U10. Body boundaries around docstrings are not explained
- **v1:** `inspect` reports `body_start` at the docstring, so `replace_body` code must restate the
  docstring to keep it (or relies on the "kept unless your code starts with its own" rule, which
  the agent could not confirm from `inspect` output). (P4-1)
- **v2: yes** (same `body_start`/`body` model; tool-surface docs don't define where a body
  starts relative to a docstring).
- **Fix:** document it in `tool-surface.md`, and return `docstring` separately in `inspect`.

### U11. Wrong argument names get a bare "required" refusal
- **v1:** `text_edit` called with `old_text`/`new_text` (names common in other edit tools) got
  `invalid_arguments: find, replace required`, with no hint that the unknown keys were the
  problem. (P4-2)
- **v2: yes.** FastMCP validates against the typed signature: missing `find`/`replace` report
  "Field required", and unknown keys are dropped silently.
- **Fix:** reject unknown keys by name and suggest the nearest parameter
  (`old_text` -> did you mean `find`?).

### U12. Rename on a pack without rename support says `unknown_target`
- **v2 (found by P4-3 while writing tests against v2):** `apply_rename` with a pack that has no
  rename hooks refuses `unknown_target: cannot locate definition name range ...`
  (`rename.py`), which reads as "the symbol does not exist". The agent lost a round-trip
  thinking its fixture was wrong.
- **v2: yes.**
- **Fix:** a distinct code (`unsupported_operation`, naming the pack) when the pack cannot supply
  a name range, kept separate from a real missing symbol.

### U13. Write results disagree on `ok`
- **v1:** `text_edit` returns `ok` and `applied`; `apply_batch` and `insert_adjacent` return only
  `applied`, so a client checking `ok` reads a success as a failure. (P5-4, P6-1)
- **v2: fixed.** Every `tx_commit` envelope carries `ok` (and `applied` on writes).

### U14. A batch op without `op` is reported as "unknown op None"
- **v1:** `apply_batch` with an op dict missing `op` refuses `unknown op None`; `path` inside an op
  (it is top-level in v1) refuses with an allowed-keys list that doesn't say where `path` goes. (P6-2b)
- **v2: yes** for the first: `tx.plan_batch` says `unknown batch operation None`. (v2 takes `path`
  per edit, so the second does not apply.)
- **Fix:** `invalid_arguments: edit[i] is missing 'op'` when the key is absent.

### U15. `unknown_target` from `insert_adjacent` doesn't name the missing anchor
- **v1:** an `insert_adjacent` preview after a `name_path` that did not exist yet refused
  `unknown_target` with the hint "error.detail says exactly what is missing", but the envelope did
  not name the anchor; the agent had to infer it. (P6-6)
- **v2: to verify.** v2's hint is the generic "no matching target"; the message must carry the
  path and `name_path` that failed to resolve, plus the nearest existing names.
- **Fix:** put `path`, `name_path` and up to 5 close matches in `error.detail` for every
  unknown_target refusal.

## Swarm / concurrency

### S1. Undo retention is repo-wide and small
- `ZHAO_UNDO_ENTRIES` defaults to 20 batches **for the whole repo**. In a swarm, other agents'
  commits prune an agent's batches before it can undo them. The swarm test had to raise it to
  100000. (P1-T6)
- **v2: yes** (`journal.DEFAULT_MAX_BATCHES`, `_prune`).
- **Fix:** retention by age and/or per-session quota, never pruning a batch younger than N
  minutes; report `undo_expired` distinctly from `unknown_target`.

## Not Zhao (recorded so they aren't re-reported)
- `zh` wrapper traceback on error envelopes, and shell quoting for multi-line code. Fixed in
  the wrapper (`zh <tool> @args.json`). **v2: n/a**
- "File changed on disk" notices after an agent's own `zh` edit: Claude Code file tracking.
  **v2: n/a**
- Test demo pack: refs only from `call(name)`; no container check spec. Test fixture behaviour.
  **v2: n/a**
