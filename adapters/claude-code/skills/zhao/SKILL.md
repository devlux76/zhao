---
name: zhao
description: Use before reading, editing, renaming or refactoring code in a repository Zhao indexes. Prefer Zhao's structural preview and apply over raw Edit, so changes address symbols by name_path and are previewed, validated and journaled.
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
- Keep the `revision`. Pass it back as `revision` to `replace_body`. A mismatch
  is a `stale_revision` refusal, not a silent write to the wrong target.

## 3. Edit: preview first

`replace_body {path, name_path, code, revision?, indent?, apply=false}`

- `apply=false` is the default. It is a dry run that returns `{ok, diff,
  bytes_changed, validation}` and changes nothing. Read the diff and the
  validation before going further.
- `apply=true` writes atomically, journals the pre-image and reindexes. It
  returns `{applied, new_revision, batch_id, diff, bytes_changed, validation}`.
- The preview is a promise. For the same inputs, the apply's diff, byte count
  and validation match the preview. A clean preview means a clean apply.
- Use `replace_body` for symbol bodies. Fall back to raw Edit only for content
  that is not a symbol body (for example, a new file or a module-level
  statement). Say so when you do.

## 4. Validate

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
- `stale_revision`: the file changed since your pinned `revision`. Re-inspect
  for the current revision and retry.
- `syntax_rejected`: the new body does not parse. `validation.errors` gives
  byte ranges. Fix `code` and preview again.
- `unindexed_file`: the path is not in the index. Run `reindex` or
  `activate_repo`, then retry.
- `no_active_repo`: a read or write ran before activation. Call `activate_repo`.

If files changed outside Zhao, `status` reports them as `stale`. Run `reindex`
before editing. Resolution is preserved.

## Undo

`undo {path?, batch_id?, apply=false}` reverses the most recent applied edit.

- `apply=false` is the default. It peeks the journal and reports the
  `pre_revision` that would be restored, without changing anything. Preview
  here too.
- `apply=true` restores the pre-image atomically and reindexes.
- Use undo when an applied edit validated but was semantically wrong, or hit
  the wrong symbol. Undo refuses `unknown_target` when there is no history and
  `stale_revision` when the file changed after the batch. It does not overwrite
  newer work.

## Rules

- Never guess a `name_path`. Resolve it with `where`, `outline` or `inspect`.
- Never apply without reading the preview's `diff` and `validation`.
- Never bypass a refusal by switching to raw Edit on the same symbol.
