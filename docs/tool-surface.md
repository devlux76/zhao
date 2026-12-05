# Zhao — Tool Surface (agent-facing API)

Status: draft v0.2 · The contract agents program against. Identical semantics
over MCP stdio and streamable-HTTP. Mechanics: [edit-engine.md](edit-engine.md).

## 1. Conventions

- **Targets.** Write tools and `inspect` accept:
  ```json
  { "path": "pkg/mod.py", "name_path": "Class/method" }
  { "path": "pkg/mod.py", "struct_path": "body[3]/else_clause" }
  { "handle": "h_…" }          // opaque, revision-tagged, from a prior read
  ```
- **Revisions.** Reads include `revision` (file sha256). Writes may pin
  `revision`; pinned-but-stale ⇒ rejected with re-resolved candidates (I3).
- **Preview.** Mutation tools take `apply: bool`. Default is dry-run (policy P1,
  configurable per repo/deployment for trusted autonomous workflows).
- **Budgets.** List reads accept `budget` (max tokens) and return
  `truncated: true` + cursor when capped.
- **Errors.** Structured, actionable, never prose-only:
  ```json
  { "error": { "code": "ambiguous_target", "message": "2 symbols match",
               "candidates": [ {"path":"…","name_path":"…","range":[120,480]} ] } }
  ```

### Error taxonomy

| Code | Meaning | Recovery |
|---|---|---|
| `unknown_target` | 0 candidates | re-navigate |
| `ambiguous_target` | >1 candidates, list attached | pick one, retry |
| `stale_revision` | pinned revision superseded, or an indexed file's disk bytes changed or disappeared | re-read, reindex, retry |
| `overlap_conflict` | batch splices overlap | split/re-plan |
| `python_target_missing` | no declared Python minimum | declare `project.requires-python` or set `ZHAO_PYTHON_TARGET` |
| `python_target_invalid` | malformed/unsupported Python target | correct the metadata or override |
| `python_validator_unavailable` | the target needs an unavailable interpreter | install the requested interpreter; see error detail |
| `syntax_rejected` | result fails parse; ERROR nodes located | fix snippet |
| `scope_uncertain` | rename resolution incomplete | review sites |
| `check_failed` | container check refused the proposed edit | inspect the `check` result and retry |
| `unindexed_file` | path has no entry in the active repo's index (or uses an unsupported language) | activate the owning repo or reindex |
| `outside_active_root` | resolved path escapes the active repo root (traversal, out-of-root absolute, escaping symlink) | address a file inside that root, or activate its repo |
| `ambiguous_root` | several repos are active on one connection and `root` was not named | pass `root=<absolute repo path>` |
| `embedding_contract` | endpoint wrong model/version | fix endpoint ([embeddings.md](embeddings.md)) |
| `budget_exceeded` | response capped | continue with cursor |

## 2. Read tools

File-scoped reads (`outline`, `inspect`, `diagnostics`) accept a repo-relative
path or an in-root absolute path (the exact form write tools echo back). They
resolve against the active root BEFORE reading: `..` traversal, out-of-root
absolute paths, and symlinks that escape the root refuse with
`outside_active_root`.

- **`outline`** `{path, depth=1, budget}` → symbols, kinds, signatures, ranges;
  no bodies; revision.
- **`inspect`** `{target, include:[body,docstring,parent]}` → source, range,
  body_range, revision, handle.
- **`where`** `{name, kind?, budget}` → declarations across the repo.
- **`uses`** `{target}` → reference sites grouped by kind, containing symbol,
  `resolved` flag; unresolved listed separately.
- **`impact`** `{target, depth=3, budget}` → breadth-first users-of-users,
  layered, deduplicated, capped.
- **`search`** `{pattern|query, lang, paths?}` → structural matches (metavariable
  mode or tree-sitter query mode), ranges, captures.
- **`trail`** *(M4)* `{task, budget}` → ranked reading list (definitions + design
  sections), graph proximity + identifier overlap; optional embedding rerank.
- **`diagnostics`** `{path}` → parse status, error nodes, last check. It refuses
  `unindexed_file` when the path has no index entry and `stale_revision` when
  the indexed file was removed from disk. For an indexed file that changed on
  disk, `parse_errors` come from the live bytes and `revision` is their
  sha256, while `indexed_revision` plus `graph_stale: true` identify
  `unresolved`/`external` as data from the index, not the live source.
- **`check`** `{repo_path, files?}` → `{ok, checks, error}`. Each check reports
  `image`, `digest`, `exit_code`, bounded `stdout` and `stderr`, and
  `diagnostics` with repository-relative paths and one-based lines. Omit
  `files` to check tracked files in the working tree. Explicit file paths are
  relative to `repo_path`. The tool is read-only and can run before activation.
  If an image is missing, run `zhao images refresh` on the Docker host.
  Over stdio — the supported release surface — `check` is trusted-local: an
  explicit `repo_path` may name any local repository, exactly like the CLI,
  and is deliberately not bounded by `activate_repo`. The same handler is
  registered over streamable-HTTP, but HTTP is not yet a supported release
  surface for this tool: it has no active-root gate, and HTTP auth/concurrency
  remain in the audit (#74). Current built-in specs verify syntax/parse
  validity only (Python `py_compile`, Bun transpile, `gofmt`, Elixir parse) —
  not typechecking or tests.

## 3. Write tools

All return a batch preview by default:
```json
{ "batch_id": "b_…", "apply": false,
  "validation": {"parse":"clean","error_nodes":[],"scope":"ok"},
  "diff": "…", "affected": [ {"path":"…","splices":1,"bytes_changed":214} ],
  "warnings": [] }
```
With `apply: true`, edit tools accept `check: true` to run the same container
checks on the proposed bytes before writing. A failed check returns
`check_failed` with a top-level `check` result and leaves the worktree and
journal untouched. A successful checked apply includes the `check` result and
records its image digests in the undo journal. Preview runs the usual
in-process validation.

- **`replace_body`** `{target, code, include_signature=false, apply}` → replace
  body (or whole definition); re-indented to context; decorators/signature
  preserved unless `include_signature`.
- **`rename`** `{target, new_name, strict=true, apply}` → graph-checked,
  cross-file; preview lists every affected site; uncertain sites flagged;
  strict refuses while any exist (P2).
- **`insert_adjacent`** `{target, position, code, apply}` →
  `before|after|first_in_body|last_in_body`.
- **`delete`** `{target, force=false, apply}` → reports dependents first;
  default refuses when dependents exist.
- **`text_edit`** `{path, old, new, replace_all=false, apply}` → exact-match
  escape hatch; same uniqueness discipline; parse-validated when indexed.
- **`create_file`** `{path, content, apply}` → creates a NEW file (refuses an
  existing path); journaled, so `undo` deletes it again.
- **`apply_batch`** `{edits:[…], apply}` → heterogeneous edits, one transaction;
  overlap ⇒ `overlap_conflict`.
- **`undo`** `{batch_id?, apply}` → journal-backed revert; refuses if files
  changed since the batch.

## 4. Embeddings & repo tools

- **`setup_embeddings`** `{provider?, endpoint?}` → auto-detect local
  EmbeddingGemma2, or register/verify an endpoint, or start subscription flow.
  See [embeddings.md](embeddings.md).
- **`reembed`** `{to_contract?, apply}` → resumable background re-embed for a
  model-contract migration ([embeddings.md](embeddings.md)).
- **`embedding_status`** `{}` → provider, endpoint, contract version, health.
- **`activate_repo`** `{path}` / **`status`** `{}` → indexed files, langs,
  freshness, last check, embedding state.

## 5. Worked session

```
1. where("monthly")                 → Revenue/monthly, rev ab12
2. uses(Revenue/monthly)            → 3 callers; impact(depth 2) → 9 symbols
3. inspect(Revenue/monthly)         → body + handle h_7
4. replace_body(h_7, code)          → preview: clean parse, 1-file diff
5. replace_body(h_7, code, apply=true) → applied; pytest passed
6. rename(Revenue/monthly → monthly_revenue) → preview: 4 files, 12 sites, 0 uncertain
7. rename(..., apply=true)          → applied atomically; check passed
```

The model emitted only names and code — never a line number, diff hunk, or AST
node.

## 6. Design rules

1. Names and code in; diffs and reports out.
2. Every refusal is actionable (candidates, locations, hints).
3. Reads cheap by default; bodies only on `inspect`; lists budgeted.
4. One transaction model (single-tool writes are batches of one).
5. Surface versioned (`surface: 1`); breaking changes bump it + CHANGELOG.

## 7. Related

- [edit-engine.md](edit-engine.md) — resolution, splices, validation, undo.
- [embeddings.md](embeddings.md) — setup_embeddings / reembed semantics.
- [storage.md](storage.md) — the graph these queries traverse.
- [language-packs.md](language-packs.md) — rename/scope behavior.

### Python syntax target visibility

Python diagnostics include `python_validation` and, when target resolution or
validation cannot run, `validation_error: {code, detail}`. Such a result is
not a clean Python validation even if `parse_errors` is empty. Python write
preview/apply responses carry the same metadata under
`validation.python_validation`; unresolved targets refuse before journaling.
Container `check` responses expose `python_validation` at the top level and
identify their validator as `container:python:<target> (py_compile)`.

The target is `ZHAO_PYTHON_TARGET` (explicit `3.<minor>`) when set, otherwise
the minimum minor satisfying the active root's `project.requires-python`.
`.python-version` is not a compatibility promise. Coverage is `minimum-only`;
AST emulation is best-effort and does not check import/runtime compatibility.
CI/tox matrices, subproject discovery and versioned builtin/stdlib inventories
are outside this first implementation. Container image digests are reported
by the existing check machinery; selecting an immutable digest is a follow-up.

The whole Python post-image must pass target syntax validation. Existing
parse errors do not exempt new edits; a repair that makes the file valid may
proceed. `zhao images refresh` warns and skips a pack whose target cannot be
resolved, allowing other language images to refresh. It returns nonzero if
nothing was refreshed.
