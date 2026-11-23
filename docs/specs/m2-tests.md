# M2 Test Spec — Write Surface + MCP + Dogfooding

Status: draft · Owner: orchestrator · Tests implement [m2.md](m2.md).
Red-first; hermetic (tmp repos/stores); existing suites stay green.
Files under `tests/m2/`. Reuse m1 fixture builders where practical.

## 1. write preview — tests/m2/test_write_preview.py

| Case | Given | When | Then |
|---|---|---|---|
| clean preview | indexed proj, add fn | preview_replace_body("return a - b") | ok=True, no mutation on disk, validation clean, diff non-empty, bytes_changed>0 |
| unknown target | name_path absent | preview | ok=False, error_code=unknown_target, no mutation |
| ambiguous target | two same-name top-level fns | preview | ambiguous_target + candidates list (≥2, with paths/ranges) |
| stale revision | pin wrong revision | preview | stale_revision + re-resolved candidates; no mutation |
| correct revision | pin current sha256 | preview | ok=True |
| syntax rejected | code="return +" | preview | syntax_rejected + error ranges; no mutation |
| I1 preservation | valid replace | preview | new_source bytes outside body identical (shifted-offset suffix) |
| CRLF / tabs / UTF-8 | variant sources | preview | endings/encoding preserved outside splice |
| unindexed file | path not in graph | preview | unindexed_file |

## 2. write apply + journal — tests/m2/test_write_apply.py

| Case | Given | When | Then |
|---|---|---|---|
| apply writes | clean preview | apply_replace_body | disk bytes == new_source; applied=True; new_revision == sha256(disk); batch_id present |
| apply reindexes | applied | read.where/uses | graph reflects new body (symbol ranges updated) |
| broken never applies | code="return +" | apply | applied=False, syntax_rejected, disk UNCHANGED, no journal entry |
| stale never applies | wrong revision pin | apply | stale_revision, disk unchanged |
| atomicity | apply | inspect during/after | no partial file (tmp+rename); final == expected |
| undo restores | applied edit | undo_last | disk == pre_image; revision == pre_revision; graph reindexed |
| undo refuses changed | applied, then external edit | undo_last | stale_revision; disk unchanged |
| undo no history | fresh file | undo_last | unknown_target / no-history error (structured) |
| sequential edits | two applies | undo_last | undoes most recent only |

## 3. search fix — tests/m2/test_search_fix.py

| Case | Given | Then |
|---|---|---|
| capitalized findable | class `Service` indexed | search("service") → Service ranked; search("Service") → Service |
| prefix lowercase | `helper` | search("help") → helper |
| digit exact | symbol `u1` | search("u1") → u1 only; NOT every doc |
| digit no garbage | `u1` + others | search("u1*") treated as exact digit token → u1 (no wildcard garbage) |
| mixed case prefix | `parseURL` | search("parse") → parseURL |

## 4. MCP conformance — tests/m2/test_mcp_server.py + test_mcp_write.py

(Shared helpers: tests/m2/mcp_util.py; mcp_env fixture: tests/m2/conftest.py.
Split into two test modules for the repository's ≤500-line rule.)

Drive the real server over stdio with the mcp SDK client (subprocess
`python -m glyphon.mcp_server`), tmp repo.

| Case | When | Then |
|---|---|---|
| initialize | client connect | server info, capabilities tools |
| tools/list | list | expected tool set present; descriptions non-empty (loop guidance) |
| activate + status | activate_repo(tmp proj), status | files>0, surface==1 |
| read round-trip | outline/where/uses/impact/inspect/search/diagnostics | shapes per m2.md; revision present on file reads |
| replace preview | replace_body apply=false | preview shape; disk unchanged |
| replace apply | apply=true | applied; disk changed; new_revision |
| apply resolves new calls | replace `add` body with `return sub(a, b)`, apply=true | uses(sub) gains (arith.py, add) — resolution ran, not just the splice; uses(add) keeps (caller.py, use_add) |
| error taxonomy | ambiguous/unknown/stale/syntax calls | isError=True; error.code correct; candidates attached where specified |
| undo | after apply, undo apply=true | restored |
| reindex | modify file externally, reindex | status stale cleared; graph updated |

## 5. adapter — tests/m2/test_adapter.py

| Case | Then |
|---|---|
| snippet valid | opencode.json.snippet parses as JSON; has mcp local command entry for glyphon-mcp |
| guidance present | guidance.md covers loop, refusals, preview-first, undo |

## 6. Dogfooding (M2.3, eval/dogfood/) — run after M2.1/M2.2 green

- ≥10 real tasks on a THROWAWAY CLONE of this repo (never the live worktree):
  e.g. add docstring to a named fn, change a return expression, swap a loop
  for a comprehension, fix an off-by-one in a body, rename a local via body
  rewrite, insert a guard clause. Each: target name_path + instruction +
  ground-truth check (byte/semantic).
- Agent drives ONLY via MCP client (no direct file writes); records calls.
- **Navigation intelligence is part of the gate:** at least half the tasks
  must require where/uses/impact/search to locate or verify the target (not
  pure splice tasks); record which read tools each task used. Glyphon is
  graph + resolution + AST editing — the dogfood must exercise all three.
- Runner scores: apply failures, fidelity (I1 outside splice), wrong-target,
  completion. Gates: <1% apply failure, 0 fidelity, 0 wrong-target.
- Results → eval/dogfood/results.md.

## 7. Hygiene

- Full suite green incl. all prior (175+); no network; tmp only; deterministic.
- Red evidence recorded before implementation per slice.
