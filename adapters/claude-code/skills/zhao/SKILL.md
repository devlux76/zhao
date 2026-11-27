---
name: zhao
description: Use before reading, editing, renaming, deleting or refactoring code in a repository Zhao indexes. Prefer Zhao's structural preview and apply over raw Edit, so changes address symbols by name_path and are previewed, validated and journaled.
---

# Zhao: navigate, address, preview, apply, validate

Zhao edits code structurally. You address a symbol by its `name_path`, never
by line number. Line numbers and byte ranges are outputs (previews and
listings), not inputs. Every apply, undo and reindex refreshes the code graph
and cross-file resolution, so the read tools stay accurate after each change.

Tools are exposed by the `zhao` MCP server. Names below are the server's tool
names.

## 0. Activate

Start every session with `activate_repo {path}`. The server holds one active
repository per process. Calling `status` before activation returns an honest
empty state (`repo: null`, zero counts), not an error.

## 1. Navigate

Find the target and its blast radius before touching anything.

- `where {name}`: where a name is defined across files.
- `outline {path}`: a file's symbols with byte ranges and the file `revision`.
- `search {query}`: identifier search when you know only part of a name.
- `uses {name_path}`: resolved call sites that depend on a symbol.
- `impact {name_path, depth}`: layered users-of-users (default depth 3).

## 2. Address

- `inspect {path, name_path}`: the full symbol record (`body_start`,
  `body_end`, `sig_hash`) and the file `revision`. This is the address you edit.
- Keep the `revision`. Pass it back as `revision` to any write tool. A mismatch
  is a `stale_revision` refusal, not a silent write to the wrong target.

## 3. Choose the edit tool

| Intent | Tool |
|---|---|
| Replace the body of an existing symbol | `replace_body {path, name_path, code}` |
| Add a new definition before or after a symbol | `insert_adjacent {path, name_path, position, code}` |
| Remove a whole definition | `delete {path, name_path}` |
| Rename a definition and all its resolved uses across files | `rename {path, name_path, new_name}` |
| Several edits to one file, all or nothing | `apply_batch {path, ops}` |
| Literal text change with no symbol address (escape hatch) | `text_edit {path, find, replace}` |

- Prefer the structural tools. `text_edit` requires `find` to occur exactly
  once in the file, and it addresses no symbol.
- Use `rename`, not `text_edit` or a find-and-replace, to change a name that
  other code uses. `rename` edits the definition and its resolved use and import
  sites together, and it checks scope uncertainty first.
- Use `apply_batch` when one change needs several ops in one file. Each op is
  `{op: replace_body|insert_adjacent|delete|text_edit, ...args}` without
  `path`, `revision` or `apply`. Ops run in order against the evolving source.
  Any refusing op refuses the whole batch, with no mutation.
- Fall back to raw Edit only for content no Zhao tool addresses, such as a new
  file. Say so when you do.

## 4. Preview, then apply

Every write tool defaults to `apply=false`. That is a dry run. It returns
`{ok, diff, bytes_changed, validation}` (`rename` also returns `sites` and
`uncertainty`) and changes nothing.

- Read the `diff` and `validation` before you apply.
- Set `apply=true` only after a clean preview. Apply then returns `applied`,
  `new_revision`, `batch_id`, `diff`, `bytes_changed` and `validation`.
- The preview is a promise. For the same inputs, apply's diff, byte count and
  validation match the preview.
- Apply writes atomically, journals the pre-image and reindexes. Resolution is
  preserved, so a call you introduce becomes a resolved `uses` edge.

Every apply is journaled under a `batch_id`. `rename` journals every affected
file under one `batch_id`.

## 5. Validate

After an apply:

- `diagnostics {path}`: `parse_errors` from a live reparse, and `unresolved`
  references.
- `uses {name_path}`: confirm a newly introduced call resolved.
- `status`: confirm `stale` is empty and the counts look right.

Broken syntax is never applied (`syntax_rejected`), so a successful apply has
already parsed.

## Refusals are actionable

Refusals come back as `{error: {code, message, candidates?}}` with
`isError=true`. Re-read and retry. Do not guess.

- `unknown_target`: the `name_path` is absent. Re-run `outline`, `where` or
  `inspect` and use an exact target.
- `ambiguous_target`: more than one match. `candidates` lists `path`,
  `name_path` and `range`. Pick one and retry with the disambiguated target.
- `ambiguous_match`: a `text_edit` `find` string occurs more than once.
  `error.occurrences` gives the count. Make `find` unique, or use a structural
  tool.
- `stale_revision`: the file changed since your pinned `revision`. Re-inspect
  for the current revision and retry.
- `syntax_rejected`: the new code does not parse. `validation.errors` gives
  byte ranges. Fix `code` and preview again.
- `has_callers` (`delete`): resolved callers exist. `error.callers` lists them.
  Rename or migrate them first.
- `collision` (`insert_adjacent`, `rename`): the name already exists at that
  scope. Choose another name.
- `scope_uncertain` (`rename`): dynamic dispatch, `getattr`, re-exports or
  shadowing may hide sites. `error.uncertainty` lists them. `strict=true` is
  the default and refuses. Review the uncertainty before you consider
  `strict=false`, which previews and applies with explicit warnings.
- `batch_conflict` (`apply_batch`): the ops conflict with each other. Split or
  reorder them.
- `unindexed_file`: the path is not in the index. Run `reindex` or
  `activate_repo`, then retry.
- `no_active_repo`: a read or write ran before activation. Call `activate_repo`.

If files changed outside Zhao, `status` reports them as `stale`. Run `reindex`
before editing. Resolution is preserved.

## 6. Undo

`undo {path?, batch_id?, apply=false}` reverses an applied edit.

- `batch_id` undoes one whole batch. That is how you revert a `rename` across
  every file it touched: `undo {batch_id, apply:true}`.
- `path` alone undoes the most recent applied edit to that file.
- `apply=false` is the default. It peeks the journal and reports the
  `pre_revision` that would be restored, without changing anything. Preview
  here too.
- `apply=true` restores the pre-image atomically and reindexes.
- Undo refuses `unknown_target` when there is no history and `stale_revision`
  when the file changed after the batch. It does not overwrite newer work.

## Rules

- Never guess a `name_path`. Resolve it with `where`, `outline` or `inspect`.
- Never apply without reading the preview's `diff` and `validation`.
- Never pass `strict=false` on `rename` without reading the uncertainty first.
- Never bypass a refusal by switching to raw Edit on the same symbol.
