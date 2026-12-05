# Zhao guidance for OpenCode

This is the same read-first workflow shipped as the `zhao` skill at
[`skills/zhao/SKILL.md`](skills/zhao/SKILL.md). Keep the two in sync. Use the
server's short tool names below; in OpenCode 2.x they are calls to
`tools.zhao.<tool>` inside `execute`, or `zhao_<tool>` when Code Mode is off.

# Zhao: navigate, address, preview, apply, validate

Zhao edits code structurally. Address a symbol by `name_path`, never by line
number. Line numbers and byte ranges are outputs (previews, listings), not inputs.

Tool names below are the server's short names. OpenCode 2.x exposes MCP tools
through Code Mode: inside an `execute` block call
`tools.zhao.<tool>({...})`, for example `tools.zhao.activate_repo({path: "/repo"})`.
If Code Mode is off (`codemode: false` on the server, or the `execute` tool is
denied), the same tools are available directly as `zhao_<tool>`.
Never guess a tool name: the 19 names below come from the server itself.

## 0. Activate

- `activate_repo {path}`: pass an explicit repo root. Check the returned `repo`
  is the intended one. Repo-relative paths everywhere after that.
- One active repo per client session. Activating another replaces this
  session's repo and invalidates every earlier preview. Other sessions keep
  their own active repo; `status` shows `repo` (this session) and `roots` (all
  active roots), and an edit outside this session's root is refused with
  `outside_active_root`. If this connection activated several roots, pass
  `root=<absolute path>`; unnamed calls refuse `ambiguous_root`.
- Activation and `reindex` write index state. Activation also reconciles the
  undo journal before indexing.
- Before activation `status {}` returns `repo: null` and zero counts, not an error.

## 1. Navigate

- `where {name}`: where a name is defined across files.
- `outline {path}`: symbols with byte ranges, plus the file `revision`.
- `search {query}`: identifier search when you know part of a name.
- `uses {name_path}`: resolved call sites. It also matches same-named symbols in
  other files, so check the file and `in_symbol` of each hit.
- `impact {name_path, depth}`: layered users-of-users (default depth 3).

## 2. Address

- `inspect {path, name_path}`: `body_start`, `body_end`, `sig_hash`, `revision`.
- `read {path, offset, limit}`: plain, un-numbered content plus the on-disk
  revision; page by offset and the returned next offset.
- `revision` is the SHA-256 of the source used to compute the listed ranges.
  Pass it back to the write tool. Address reads and structural previews return
  `stale_revision` if the indexed hash differs from disk.
- When `status {}` lists a target as stale, run `reindex {}` to compare content
  hashes, then `inspect` again. Before apply, confirm the diff shows the intended
  symbol.

## 3. Choose the edit tool

| Intent | Tool |
|---|---|
| Replace the body of an existing symbol | `replace_body {path, name_path, code}` |
| Add a new definition before or after a symbol | `insert_adjacent {path, name_path, position, code}` |
| Remove a whole definition | `delete {path, name_path}` |
| Rename a definition and its resolved uses | `rename {path, name_path, new_name}` |
| Several edits to one file, all or nothing | `apply_batch {path, ops}` |
| Literal text change, no symbol address | `text_edit {path, find, replace}` |
| Create a NEW file (module, test, config) | `create_file {path, content}` |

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
- Sites come from the exact AST identifier node of each resolved reference, plus
  the definition name and resolved import names. There is no text-match fallback,
  so `add` inside `add_alias` and the keyword argument in `plus(add=1)` are never
  selected. Read every site range in the diff anyway.
- Strict (default) refuses `scope_uncertain` when an old-name whole-word
  occurrence in an affected file is not a selected site (such as `plus(add=1)`),
  or when a relative re-export binding (`from .mod import name`) of the old name
  sits in an affected file, even if its range is selected. Under `strict=false`,
  unselected occurrences stay unchanged. The scan covers only the affected files:
  the definition file, the resolved users, and the files that import the name.
  Uses outside that set are not scanned. A wrong site that was selected is not in
  the scan, so strict mode does not catch it either.
- `collision` can come from a module-level binding in a caller file, not only the
  definition file.
- `revision` pins the definition file only. Every file the preview reads must
  match its indexed hash, or it refuses `stale_revision`. That covers the affected
  files and the reverse importers of the definition file, even one that is not
  affected. Reindexing that file is accepted, so preview again after any such
  change.
- `strict=false` applies the selected sites with warnings. Read `error.uncertainty`
  first.

## 4. Preview, then apply

- Every write tool defaults to `apply=false`, a dry run. Single-symbol tools and
  `apply_batch` return `{ok, diff, bytes_changed, validation}`. `rename` returns
  per 3a. `undo` returns per 6.
- Read before any apply, per tool:
  - `replace_body`, `insert_adjacent`, `delete`, `text_edit`, `apply_batch`,
    `create_file`: the
    `diff` and the `validation`.
  - `rename`: every site range in the `diff`. There is no validation.
  - `undo`: the preview's `ok` and, for the path form, its `revision`. There is no
    diff.
- A successful preview never authorizes a write. Apply only after reading it.
- Apply recomputes the edit from current bytes and index. The single-file write
  re-checks disk just before journaling. Apply journals the pre-image and reindexes.
- A preview goes stale when any of these happens after it:
  - the target file changes (its pinned `revision` no longer matches);
  - ANY other file changes, even with the target's revision unchanged. That can
    change rename sites and the affected-file set, and delete's caller check;
  - a reindex, apply or undo on that file or repo;
  - activation of another repo (preview again after you reactivate).
- Single-file writes are atomic. `rename` writes each file atomically, but the set
  is not atomic (see 3a and section 6).

## 5. Validate

After an apply:

- `diagnostics {path}`: `parse_errors` from a live reparse, unresolved refs, and external refs (stdlib/dep calls, never broken-call noise).
- `check {repo_path, files}`: run checks in local Docker images. If `files` is
  omitted, check tracked files supported by the language packs.
- `uses {name_path}`: confirm a new call resolved. Reindex reruns resolution, but
  a new call can stay unresolved.
- `status {}`: `stale` is empty and counts look right.

What validation covers: tree-sitter ERROR and missing nodes only. It is not a
compiler. It accepts some code CPython rejects (for example a module-level
`return`). Run the project's tests.

Batch ops refresh symbol ranges between steps. `delete` checks callers against the
graph from before the batch.

`status.stale` covers files already in the index. Reindex in a git checkout indexes
only `git ls-files`. A new untracked or unsupported file stays outside the index.

## Refusals: recovery

Refusals are `{error: {code, message, candidates?, callers?, occurrences?,
uncertainty?}}` with `isError=true`. Re-read and retry. Do not guess.

- `unknown_target`: name_path absent; or insert position not `before`/`after`;
  or insert snippet defines no symbol; or unknown batch op; or `text_edit` find
  absent; or `undo` with neither `path` nor `batch_id`; or no undo history.
- `ambiguous_target`: `candidates` give `path`, `name_path`, `range`. Same-file
  candidates share a `name_path`, and edit tools take no range selector, so
  retrying cannot pick one. Stop and tell the operator.
- `ambiguous_match` (`text_edit`): `error.occurrences` is ascending byte offsets.
  Make `find` unique.
- `stale_revision` recovery depends on the operation:
  - Write tool, or `rename` definition file: the pinned `revision` no longer
    matches disk. `inspect` for the new revision, read the diff again, preview.
  - `rename` other file (affected, or a reverse importer): its disk bytes differ
    from the index. Reindex it if the change is yours, then preview again. Do not
    apply from a preview made before the reindex.
  - Address read or structural edit: if the indexed hash differs from disk,
    run `reindex`, inspect the target again, and preview with the new revision.
  - `undo`: the file changed after the journaled edit. Re-inspecting cannot clear
    this, and undo will not restore over that change. Read the current file, keep
    the newer work, and tell the operator. Do not force it with raw Edit.
- `syntax_rejected`: single-symbol and batch tools put `validation.errors` byte
  ranges at the top level. Fix `code` in those ranges and preview again. `rename`
  returns no ranges. Check that `new_name` is a valid, non-keyword identifier for
  the language, then preview again.
- `has_callers` (`delete`): `error.callers` lists the resolved callers of the exact
  target identified by `path` and `name_path`. A same-named definition elsewhere is
  not counted. Migrate only callers inside the authorized scope, and surface the
  rest. Do not widen the change silently.
- `collision` (`insert_adjacent`, `rename`): name exists at that scope. Choose
  another name.
- `batch_conflict`: two `replace_body` ops, or two `delete` ops, target the same
  symbol's original range. Merge them or apply them separately. Reordering does
  not clear it. Repeated inserts and mixed-kind ops are not refused here; they run
  in order.
- `scope_uncertain` (`rename`): see 3a.
- `write_failed` (`rename`): an OS error while writing. The code tries to restore
  the files already written. If that also fails, the tree can be mixed. Check
  `status` and `diagnostics` before retrying.
- `empty_batch` (`apply_batch`): `ops` is an empty list. Preview and apply both
  refuse before any write. Send at least one op.
- `unindexed_file`: `reindex {}` (or `activate_repo {path}`), then retry.
- `no_active_repo`: `activate_repo` first.

## 6. Undo

`undo {batch_id?, path?, apply=false}`. The preview returns `{ok, revision,
error_code}`. It has no input `revision`, and no `diff` or `validation`.

- Nothing is restored until `apply=true`. Both forms preview first.
- Give `batch_id` or `path`. If both are given, `batch_id` wins. Neither refuses
  `unknown_target`.
- Batch form (the one for renames): preview with `undo {batch_id}`, then apply
  with `undo {batch_id, apply:true}`. The preview's `revision` is null. Apply
  checks every remaining entry of the batch against its post-image before any
  write, and refuses `stale_revision` with no writes if one differs.
- Path form: `undo {path}` restores the latest journaled edit for that path. The
  preview's `revision` is the old hash that would be restored. If that edit was
  one file of a rename, only that file is restored and its journal entry is
  consumed. Other files stay changed.
- Because consumed entries are gone, a later batch undo restores only the entries
  still present. Use the batch form for renames, and avoid path undo on part of a
  rename unless you mean it.
- Batch undo checks every post-image before any write, then rechecks each file
  just before restoring it. If a restore fails or a file changed mid-restore
  (`stale_revision`, `write_failed`), the completed restores are rolled back to
  their post-images. If that rollback fails (`rollback_failed`), the tree can be
  mixed. The journal is kept on any failure.
- Undo checks the post-image hash, then writes. A change between the check and the
  write is not caught.
- The undo preview never writes source files, never reindexes and never consumes
  an entry. It can create the per-repo journal and quarantine a legacy shared
  journal (see README).

## Rules

- Never guess a `name_path`. Resolve it with `where`, `outline` or `inspect`.
- Never apply without its preview: read the `diff` and `validation` for single-symbol
  and batch edits, every site range for `rename`, and the `ok`/`revision` for `undo`.
- Never apply from a preview older than the last change to any file it read, a
  reindex, an apply or an activation (see section 4).
- Never send an empty `ops` list to `apply_batch`. It is refused `empty_batch` and
  writes nothing; send at least one op.
- Never migrate a `has_callers` hit until you have verified it calls the target.
- Never pass `strict=false` on `rename` without reading the uncertainty first.
- Never bypass a refusal with raw Edit on the same symbol.
- Stop if the target file is still `stale` after `reindex`.
