---
name: zhao
description: Use before reading, editing, renaming, deleting or refactoring code in a repository Zhao indexes. Prefer Zhao's structural preview and apply over raw Edit, so changes address symbols by name_path and are previewed, validated and journaled.
---

# Zhao: navigate, address, preview, apply, validate

Tool names below are the server's short names. OpenCode 2.x exposes MCP tools
through Code Mode: inside an `execute` block call
`tools.zhao.<tool>({...})`, for example `tools.zhao.activate_repo({path: "/repo"})`.
If Code Mode is off (`codemode: false` on the server, or the `execute` tool is
denied), the same tools are available directly as `zhao_<tool>`.
Never guess a tool name: the 19 names below come from the server itself.

Zhao edits code structurally. Address a symbol by `name_path`, never by line
number. Line numbers and byte ranges are outputs (previews, listings), not inputs.
One Zhao server is usually SHARED by many agents (HTTP): everything below is
safe to do while other agents edit the same repo.

## 0. Activate

- `activate_repo {path}` with the ABSOLUTE repo root. Relative, empty or `.`
  paths refuse `invalid_path`; a path inside (or containing) a root this
  connection already holds refuses `overlapping_root`. Check the returned repo.
  Use repo-relative paths after that.
- `status {}` shows repo, roots (THIS connection's roots only) and my_batches (the
  batch ids this session applied, newest last). With several roots active pass
  `root=<absolute path>` on calls; unnamed calls refuse `ambiguous_root`. An edit
  outside the root refuses `outside_active_root`.
- Zhao indexes git-tracked plus untracked-but-not-ignored files with a supported
  extension. Edits made with other tools, new files and deleted files are picked
  up automatically before every call: `reindex {}` is rarely needed.

## 1. Navigate

- `where {name}`: where a name is defined (exact matches first).
- `outline {path}`: the file's def/class symbols (methods as `Class/method`)
  with byte ranges and a per-symbol revision. Module-level constants are not
  symbols: edit them with `text_edit`.
- `search {query, limit, path}`: identifier search; limit defaults to 20 (max
  200); path keeps hits under a directory prefix or one exact file.
- `uses {name_path}`: resolved call sites, including `mod.func()` calls,
  function-local imports and tests. Each hit names its target file and target,
  so same-named definitions elsewhere are easy to tell apart. Instance method
  calls (`obj.method()`) are dynamic and are NOT listed.
- `impact {name_path, depth, detailed}`: users-of-users layers; detailed=true
  adds the file of each name.

## 2. Address

- `inspect {path, name_path}` returns the symbol, its SOURCE, the file revision
  and its symbol revision. Read the code here instead of opening the file.
- `read {path, offset, limit}` returns a plain, un-numbered window of any repo
  text file plus its on-disk revision; page by offset and the returned next
  offset. Use it for files `outline`/`inspect` cannot address.
- name_path is EXACT: `func`, `Class`, `Class/method`, `outer/inner`
  (Python also accepts `Class.method`). `run` is the module-level run, never
  `Box/run`.
- Reading (inspect/outline) or previewing pins that symbol for THIS session:
  a later apply without `revision` refuses `stale_revision` if anyone changed
  that symbol meanwhile. Edits to OTHER symbols of the same file never
  conflict. Passing `revision` explicitly also works (file revision or the
  symbol revision).

## 3. Choose the edit tool

| Intent | Tool |
|---|---|
| Replace a body, or a whole definition (signature change) | `replace_body {path, name_path, code}` |
| Add new definitions before or after a symbol | `insert_adjacent {path, name_path, position, code}` |
| Remove a whole definition | `delete {path, name_path}` |
| Rename a definition and its resolved uses | `rename {path, name_path, new_name}` |
| Several edits to one file, all or nothing | `apply_batch {path, ops}` |
| Literal text change (constants, imports, README, toml, json) | `text_edit {path, find, replace}` |
| Create a NEW file (module, test, config) | `create_file {path, content}` |

- `replace_body` code is EITHER the body only (an existing docstring is kept
  unless the code starts with its own) OR the complete definition starting with
  its def/class line (and decorators); the name must stay the same
  (`name_mismatch`).
- `insert_adjacent` code must be complete definitions (`no_definition`
  otherwise); position is before or after (`invalid_position` otherwise). Blank
  lines follow PEP 8.
- `text_edit` find must occur exactly once. It also edits non-code text files in
  the repo (journaled, undoable, no syntax check). CRLF files stay CRLF.
- `apply_batch` ops are `{op, ...args}` without path, revision or apply:
  replace_body {name_path, code, indent?}, insert_adjacent {name_path, position,
  code}, delete {name_path}, text_edit {find, replace}. Unknown ops or keys and
  missing keys refuse `invalid_op` naming the op index. Ops run in order on the
  evolving source, so you can rewrite a caller and then delete the helper in one
  batch. Any refusing op refuses the whole batch; error.detail names the op.
- Moving code to ANOTHER file is two edits (insert or text_edit in the
  destination, then delete or text_edit in the source): two batch ids.
- New files: create them with your normal file tool; Zhao indexes them on the
  next call.

### 3a. `rename` limits

- Preview returns {ok, sites, uncertainty, diff, bytes_changed, candidates}.
  Apply adds the batch id and new revisions. There is no validation block.
- Sites come from resolved references (including `mod.func()` calls), the
  definition name and resolved import names; there is no text-match fallback.
- Uncertainty lists occurrences that may need renaming but are not provable
  sites: unresolved whole-word occurrences in affected files, re-export
  bindings, and for a METHOD every `obj.method()` call in the repo.
  Strict (default) refuses `scope_uncertain`; `strict=false` applies the sites
  and returns the uncertainty as warnings. Read it first.
- new_name must be a valid identifier and differ from the current name
  (`invalid_name`). `collision` can come from any affected file.
- Undo a rename ONLY with `undo {batch_id}`.

## 4. Preview, then apply

- Every write tool defaults to `apply=false`, a dry run returning
  {ok, diff, bytes_changed, validation}. Read the diff before applying.
- `apply=true` journals the pre-image, writes atomically and reindexes. It
  returns {applied, new_revision, batch_id, diff, bytes_changed, validation}
  plus a new_unresolved list when the write left calls pointing at nothing:
  fix them, or undo the batch. Keep every batch id.
- Validation: tree-sitter errors, and for Python the CPython compiler (empty or
  comment-only bodies, bad indentation, a class left empty all refuse
  `syntax_rejected`; error.detail gives line, column and reason). It is not a
  type checker: run the project's tests.

## 5. Validate

- `diagnostics {path}`: parse errors (live reparse plus CPython compile errors
  for Python), unresolved calls (nothing defines them), dynamic calls
  (`obj.method()`) and external calls (builtins, stdlib, dependencies).
- `check {repo_path, files}`: syntax checks in local Docker images (Docker
  missing or stopped refuses `check_unavailable`).
- `uses {name_path}`: confirm a new call resolved.

## Refusals: recovery

Refusals are {error: {code, message, detail?, candidates?, callers?,
occurrences?, uncertainty?}} with isError=true. Read error.detail first: it
says exactly what was wrong. Fix and retry; never guess.

- `unknown_target`: the name_path, find text, batch or journal entry does not
  exist; detail suggests close names (and says constants need `text_edit`).
- `ambiguous_target`: pick one of the candidates by exact name_path.
- `ambiguous_match` (`text_edit`): make find unique (error.occurrences).
- `stale_revision`: someone changed the target since you read it. `inspect`
  again, re-read the code, preview again. For `undo`, detail names the file that
  changed (or was deleted) after the edit: keep the newer work, tell the
  operator, never force it with a raw edit.
- `syntax_rejected`: fix the code at the line and column in error.detail.
- `name_mismatch`, `no_definition`, `invalid_position`, `invalid_op`,
  `invalid_name`, `invalid_arguments`: the request itself is malformed; detail
  says which field. Fix it and retry.
- `has_callers` (`delete`): error.callers lists resolved callers, plus for a
  method possible `obj.method()` calls (marked possible). Update or remove them
  first (or in the same batch). Only callers inside the authorized scope.
- `collision`: the name already exists there (detail says where).
- `batch_conflict`: two replace_body (or two delete) ops claim the same symbol;
  merge them. `empty_batch`: send at least one op.
- `scope_uncertain` (`rename`): see 3a.
- `not_owner` (`undo {path}`): the newest edit to that file is another
  session's; undo your own edit by its batch id. `batch_member`: the newest edit
  belongs to a multi-file batch; undo the whole batch.
- `unindexed_file`: detail says why (git-ignored source, missing, binary).
- `check_failed`, `check_unavailable`: see `check`.
- `store_locked`, `write_failed`, `rollback_failed`, `internal_error`: stop,
  check `status` and `diagnostics`, re-read the target before retrying, and
  tell the operator if it repeats.
- `no_active_repo`: `activate_repo` first.

## 6. Undo

- `undo {batch_id}` (preferred): preview, then `undo {batch_id, apply:true}`.
  Restores every file of that batch, refusing `stale_revision` (detail names the
  file) rather than overwriting newer work.
- `undo {path}` reverts the newest edit to that file only when THIS session made
  it (`not_owner`) and it is not part of a multi-file batch (`batch_member`).
- Undo reports the batch id and the restored paths. The journal keeps the
  newest 1000 batches.

## Rules

- Never guess a name_path: resolve it with `where`, `outline` or `inspect`.
- Never apply without reading its preview diff.
- Never send an empty ops list to `apply_batch` (`empty_batch`).
- Never migrate a `has_callers` hit until you have verified it calls the target.
- Never pass `strict=false` on `rename` without reading the uncertainty.
- Never bypass a refusal with a raw edit on the same symbol.
- Undo only your own work, by batch id.
