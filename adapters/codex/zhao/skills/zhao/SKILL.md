---
name: zhao
description: Use before reading, editing, renaming, deleting, or refactoring code in a repository Zhao indexes. Use Zhao to find definitions and callers, then preview and apply structural edits by name_path with revision checks and undo.
---

# Navigate and edit with Zhao

The examples use server tool names. Codex exposes them as
`mcp__zhao__<tool>`, for example `mcp__zhao__activate_repo`.
Address symbols by `name_path`. Treat line numbers and byte ranges as outputs
for reading and reviewing.

## Activate and read

1. Call `activate_repo {path}` with the explicit repository root. Check the
   returned `repo` and use repo-relative file paths after activation. Each
   client session has its own active repo. Switching repos invalidates
   previews; `status` shows `repo` (this session) and `roots` (all active
   roots), and edits outside this session's root are refused with
   `outside_active_root`. If this connection activated several roots, pass
   `root=<absolute path>`; unnamed calls refuse `ambiguous_root`.
   Activation and `reindex` write index state, and activation reconciles the
   undo journal. Before activation, `status` returns a null repo and zero counts.
2. Use `where {name}` to locate definitions, `outline {path}` for a file's
   symbols and revision, and `search {query}` for partial identifier matches.
   Resolve the exact `name_path` before editing.
3. Use `uses {name_path}` to see resolved call sites. Check each hit's file and
   `in_symbol` because the lookup can include other same-named definitions.
   Use `impact {name_path, depth}` to follow callers transitively, with a
   default depth of 3.
4. Call `inspect {path, name_path}` to read the symbol record and its
   `revision`, the SHA-256 of the indexed source. Use that revision for both
   preview and apply. For a file-level edit, get it from `outline`.

## Preview and apply

| Intent | Tool |
|---|---|
| Replace a definition's body | `replace_body {path, name_path, code}` |
| Insert a definition next to a symbol | `insert_adjacent {path, name_path, position, code}` |
| Remove a definition | `delete {path, name_path}` |
| Rename a definition and its resolved uses and imports | `rename {path, name_path, new_name}` |
| Make ordered, all-or-nothing edits to one file | `apply_batch {path, ops}` |
| Replace a unique literal match | `text_edit {path, find, replace}` |

- Prefer structural edits. Use Codex's file editing tools for work outside
  Zhao's surface, such as creating a new file. Explain that fallback.
- Pass a nonempty list of `{op, ...args}` to `apply_batch`, with `path`,
  `revision`, and `apply` on the outer call. Each op addresses the intermediate
  source. A refused op stops the entire batch before any write. Caller checks
  for `delete` use the graph from before the batch.
- Preview with `apply=false` (the default). Review `diff` and `validation`
  for single-file edits. For `rename`, review every site range in `diff` and
  read `uncertainty`. Rename previews return candidate sites and omit
  `validation`.
- Once the diff matches the authorized change, repeat the call with the same
  `revision` and `apply=true`. Apply recomputes from current source and index,
  journals the pre-image, and reindexes. Save the returned `batch_id` for undo.
- Preview again after any file change, reindex, apply, undo, or repo activation.
  A change in another file can change rename sites or delete caller checks even
  if the target revision stays the same. Single-file writes are atomic.

### Rename with strict mode

- Keep `strict=true` (the default). Zhao refuses with `scope_uncertain` when
  it finds old-name occurrences outside the selected sites in the affected
  files. Read `error.uncertainty` and resolve or surface it before considering
  `strict=false`, which applies selected sites with warnings.
- The scan covers the definition file, resolved users, and files importing the
  name. Verify the effect beyond that set as needed. Review all selected sites
  in both modes. Sites come from exact AST identifier nodes of resolved
  references, so prefixes of longer names and keyword arguments are not selected.
  Strict mode refuses on an unselected whole-word occurrence in an affected file,
  and on a relative re-export binding even when its range is selected.
- `collision` can come from a binding in the definition file or in a caller.
  Choose a new name that clears the collision.
- `revision` pins the definition file. Every affected file and every reverse
  importer of the definition file must also match its indexed hash, or the
  preview refuses `stale_revision`. Reindex and preview again after one changes.
- Apply returns `new_revisions`, the `batch_id`, and site and warning details.
  Each file write is atomic. A multi-file rename can fail partway through. On
  `write_failed`, Zhao attempts rollback. Check `status` and `diagnostics`
  before retrying.

## Validate and recover

- Run `diagnostics {path}` for live parse errors, unresolved refs, and external refs (stdlib/dep calls, never broken-call noise).
  Use `uses` to confirm that new calls resolve and `status` to check stale
  files. Zhao's syntax validation checks tree-sitter error and missing nodes.
  Run the project's tests. `check {repo_path, files}` runs checks in local
  Docker images. Omitting `files` checks the supported tracked files.
- If the pinned revision changed, inspect again and review a fresh preview.
  If an address read or structural edit returns `stale_revision` because
  disk and index differ, run `reindex`, inspect, and preview with the new
  revision. Stop if the target stays stale. In Git checkouts, reindex covers
  supported files listed by `git ls-files`, and `status.stale` covers indexed
  files.
- Refusals return `isError=true` with an `error.code`. On
  `unknown_target` or `unindexed_file`, verify the inputs and index. On
  `no_active_repo`, activate first. On `ambiguous_target`, use the candidate
  paths and names to disambiguate. Stop if candidates share the same path and
  name path, since the tools have no range selector.
- On `ambiguous_match`, make `find` unique. On `syntax_rejected`, fix the
  reported validation ranges or check that a rename uses a valid non-keyword
  identifier. On `batch_conflict`, merge duplicate replacements or deletions
  of the same original range, or apply them separately.
- On `has_callers`, verify each call targets the definition before migrating
  it. Migrate only callers inside the authorized scope and surface the rest.
  Keep Zhao's refusal in force for the same edit.

## Undo

- Preview with `undo {batch_id}` for a rename or `undo {path}` for the latest
  journaled edit to one file. Check `ok` and the path preview's `revision`
  (the hash it would restore). The batch preview's revision is null. Undo
  takes a batch ID or path, with the batch ID taking precedence, and reports
  the preview without a diff.
- Repeat with `apply=true` to restore. Use the batch form for cross-file
  renames. Path undo consumes just that file's entry, leaving the rest of the
  batch for any later undo.
- Undo checks current content against the journaled post-image before writing.
  On `stale_revision`, preserve the newer changes and tell the operator.
  Batch undo checks every remaining entry first, rechecks each file before its
  restore, and rolls back completed restores if one fails. If that rollback
  fails (`rollback_failed`), the tree can be partially restored.
