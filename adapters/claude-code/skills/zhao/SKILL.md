---
name: zhao
description: Use before reading, editing, renaming, deleting or refactoring code in a repository Zhao indexes. Prefer Zhao's structural preview and apply over raw Edit, so changes address symbols by name_path and are previewed, validated and journaled.
---

# Zhao: navigate, address, preview, apply, validate

Zhao edits code structurally. Address a symbol by `name_path`, never by line
number. Line numbers and byte ranges are outputs (previews, listings), not inputs.

Tool names below are the server's short names. In Claude Code call them as
`mcp__plugin_zhao_zhao__<tool>`, for example `mcp__plugin_zhao_zhao__activate_repo`.

## 0. Activate

- `activate_repo {path}`: pass an explicit repo root. Check the returned `repo`
  is the intended one. Repo-relative paths everywhere after that.
- One active repo per process. Activating another closes the previous handle.
- Activation and `reindex` write index state. Activation also reconciles the
  undo journal before indexing.
- Before activation `status` returns `repo: null` and zero counts, not an error.

## 1. Navigate

- `where {name}`: where a name is defined across files.
- `outline {path}`: symbols with byte ranges, plus the file `revision`.
- `search {query}`: identifier search when you know part of a name.
- `uses {name_path}`: resolved call sites. It can also match same-named symbols
  in other files, so check the file of each hit.
- `impact {name_path, depth}`: layered users-of-users (default depth 3).

## 2. Address

- `inspect {path, name_path}`: `body_start`, `body_end`, `sig_hash`, `revision`.
- `revision` is the sha256 of the file's disk bytes. Pass it back as `revision`
  to a write tool. A mismatch is `stale_revision`.
- Symbol ranges come from the index, not from disk. Run `status` before you take
  an address. If the file is in `stale`, run `reindex`, then `inspect` again. If
  it is still stale, stop.
- Reindex skips a file whose mtime and size both match, even if its bytes changed.
  `status` still reports it, so a file still listed after reindex is not safe to
  edit by its ranges.
- A pinned `revision` checks the file's bytes. It does not prove the ranges point
  at your target. Before apply, confirm the diff hunk shows the intended symbol.

## 3. Choose the edit tool

| Intent | Tool |
|---|---|
| Replace the body of an existing symbol | `replace_body {path, name_path, code}` |
| Add a new definition before or after a symbol | `insert_adjacent {path, name_path, position, code}` |
| Remove a whole definition | `delete {path, name_path}` |
| Rename a definition and its resolved uses | `rename {path, name_path, new_name}` |
| Several edits to one file, all or nothing | `apply_batch {path, ops}` |
| Literal text change, no symbol address | `text_edit {path, find, replace}` |

- Prefer structural tools. `text_edit` needs `find` to occur exactly once and
  addresses no symbol.
- `apply_batch` ops are `{op, ...args}` with no `path`, `revision` or `apply`.
  Ops run in order. Any refusing op refuses the whole batch with no mutation.
- Fall back to raw Edit only for content no Zhao tool addresses, such as a new
  file. Say so when you do.

### 3a. `rename` limits

- Preview returns `{ok, sites, uncertainty, diff, bytes_changed, candidates}`.
  It has no `validation`.
- Apply returns `{applied, batch_id, new_revisions, sites, warnings, uncertainty,
  diff, bytes_changed, candidates}`. `warnings` repeats `uncertainty`. No
  `validation` either.
- "All resolved uses" is narrower than it sounds. Aliased imports keep their
  alias. A fallback matches the old identifier inside the call span, so a
  keyword argument with the same name can be selected (`plus(add=1)` when
  renaming `add`). Read every site range in the diff.
- `collision` can come from a module-level binding in a caller file, not only
  the definition file.
- `revision` pins the definition file only. Affected files must match the index
  (a stale one refuses with `stale_revision`), but a change followed by a
  reindex is accepted. Preview again after any such change.
- `strict=true` (default) refuses `scope_uncertain`. `strict=false` applies the
  provable sites with warnings. Read `error.uncertainty` first.

## 4. Preview, then apply

- Every write tool defaults to `apply=false`, a dry run. Single-symbol and batch
  tools return `{ok, diff, bytes_changed, validation}`. `rename` returns per 3a.
- Read the `diff` and `validation` before any apply.
- A successful preview never authorizes a write. Apply only after reading it.
- Apply returns `{applied, new_revision, batch_id, diff, bytes_changed,
  validation}`. It journals the pre-image and reindexes.
- "The preview is a promise" holds only if nothing changed. Apply recomputes the
  edit from current bytes and index, and the single-file write re-checks disk just
  before journaling. Require a fresh preview after any outside edit, reindex, or
  apply on the same file.
- Single-file writes are atomic. `rename` writes each file atomically, but the set
  is not atomic (see 3a and section 6).

## 5. Validate

After an apply:

- `diagnostics {path}`: `parse_errors` from a live reparse, and unresolved refs.
- `uses {name_path}`: confirm a new call resolved. Reindex reruns resolution, but
  a new call can stay unresolved.
- `status`: `stale` is empty and counts look right.

What validation covers: tree-sitter ERROR and missing nodes only. It is not a
compiler. It accepts some code CPython rejects (for example a module-level
`return`). Run the project's tests.

Batch ops refresh symbol ranges between steps. `delete` checks callers against the
graph from before the batch.

`status.stale` covers files already in the index. Reindex in a git checkout indexes
only `git ls-files`. A new untracked or unsupported file stays outside the index.

## Refusals: recovery

Refusals are `{error: {code, message, candidates?, callers?, occurrences?,
uncertainty?}}` with `isError=true`. `syntax_rejected` also carries top-level
`validation.errors`. Re-read and retry. Do not guess.

- `unknown_target`: name_path absent; or insert position not `before`/`after`;
  or insert snippet defines no symbol; or unknown batch op; or `text_edit` find
  absent; or `undo` with neither `path` nor `batch_id`; or no undo history.
- `ambiguous_target`: `candidates` give `path`, `name_path`, `range`. Same-file
  candidates share a `name_path`, and edit tools take no range selector, so
  retrying cannot pick one. Stop and tell the operator.
- `ambiguous_match` (`text_edit`): `error.occurrences` is ascending byte offsets.
  Make `find` unique.
- `stale_revision`: file changed since the pinned `revision`. Re-inspect and
  preview again.
- `syntax_rejected`: fix `code` using `validation.errors` byte ranges. Preview again.
- `has_callers` (`delete`): `error.callers` lists resolved callers. Surface them
  and migrate them. Do not widen the change silently.
- `collision` (`insert_adjacent`, `rename`): name exists at that scope. Choose
  another name.
- `batch_conflict`: two same-kind ops target the same symbol range. Reordering
  does not clear it. Merge them or apply separately.
- `scope_uncertain` (`rename`): see 3a.
- `write_failed` (`rename`): an OS error while writing. The code tries to restore
  the files already written. If that also fails, the tree can be mixed. Check
  `status` and `diagnostics` before retrying.
- `unindexed_file`: `reindex` (or `activate_repo`), then retry.
- `no_active_repo`: `activate_repo` first.

## 6. Undo

`undo {batch_id?, path?, apply=false}` returns `{ok, revision, error_code}` on
success. It has no input `revision`, and no `diff` or `validation`.

- Give `batch_id` or `path`. If both are given, `batch_id` wins. Neither refuses
  `unknown_target`.
- Batch form (the one for renames): lead with the preview, then apply with the
  same `batch_id`. `undo {batch_id}` then `undo {batch_id, apply:true}`. It
  restores every file of the batch. `revision` is null. A changed file refuses
  `stale_revision` with no writes.
- Path form: `undo {path}` restores the latest journaled edit for that path.
  `revision` is the old hash being restored. If that edit was one file of a rename,
  only that file is restored and its journal entry is consumed. Other files stay
  changed. Use the batch form for renames.
- Batch undo is not atomic across files. The check runs before any write, but the
  restores are sequential with no rollback. A failure mid-restore leaves a mix.
- Undo checks the current bytes, then writes. A change between the check and the
  write is not caught.
- Undo preview (`apply=false`) does not touch source files. It can create or
  migrate the journal directory.
- Undo never overwrites newer work: changed-since-edit refuses `stale_revision`.

## Rules

- Never guess a `name_path`. Resolve it with `where`, `outline` or `inspect`.
- Never apply without reading the preview's `diff` and `validation`. For `rename`,
  read every site range in the diff.
- Never apply from a preview older than the last outside edit, reindex or apply
  on that file.
- Never pass `strict=false` on `rename` without reading the uncertainty first.
- Never bypass a refusal with raw Edit on the same symbol.
- Stop if the target file is still `stale` after `reindex`.
