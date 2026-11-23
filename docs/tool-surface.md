# Glyphon — Tool Surface (agent-facing API)

Status: draft v0.1 · The contract agents program against. Identical semantics
over MCP and HTTP.

## 1. Conventions

- **Targets.** Write tools and `inspect` accept a `target` object:
  ```json
  { "path": "pkg/mod.py", "name_path": "Class/method" }
  ```
  or a structural target for unnamed nodes:
  ```json
  { "path": "pkg/mod.py", "struct_path": "body[3]/else_clause" }
  ```
  or an opaque `handle` returned by a prior read (revision-tagged).
- **Revisions.** Every read response includes `revision` (file sha256). Write
  calls may pin `revision`; if omitted, the harness resolves against current
  content and reports what changed. A pinned-but-stale revision is rejected
  (I3) with re-resolved candidates.
- **Dry-run default.** All mutation tools take `apply: bool = false`. Without
  `apply: true` they return a preview: diff, validation report, affected
  sites. Nothing touches disk (I6).
- **Budgets.** List-shaped reads accept `budget` (max tokens, default per
  tool) and return `truncated: true` with a continuation cursor when capped.
- **Errors.** Structured, never prose-only:
  ```json
  { "error": { "code": "ambiguous_target",
               "message": "2 symbols match 'Class/method'",
               "candidates": [ {"path": "...", "name_path": "...", "range": [120, 480]} ] } }
  ```

### Error taxonomy

| Code | Meaning | Agent recovery |
|---|---|---|
| `unknown_target` | 0 candidates | re-navigate (`where`/`outline`) |
| `ambiguous_target` | >1 candidates, list attached | pick one, retry |
| `stale_revision` | pinned revision superseded | re-read, retry with new handle |
| `overlap_conflict` | batch splices overlap | split or re-plan batch |
| `syntax_rejected` | result fails parse; ERROR nodes located | fix snippet, retry |
| `scope_uncertain` | rename resolution incomplete | review listed sites; manual edits |
| `check_failed` | applied, but check gate failed | read output; `undo` or fix |
| `unindexed_file` | parser failed on file | fall back to `text_edit` |
| `budget_exceeded` | response capped | continue with cursor |

## 2. Read tools

### `outline`
Skeleton of a file: symbols, kinds, signatures, ranges. No bodies.
```json
// request
{ "path": "pkg/mod.py", "depth": 1, "budget": 1500 }
// response
{ "path": "pkg/mod.py", "revision": "ab12…", "lang": "python",
  "symbols": [
    { "name_path": "Revenue", "kind": "class", "range": [120, 2400],
      "signature": "class Revenue:",
      "children": [ { "name_path": "Revenue/monthly", "kind": "method",
                      "range": [300, 900], "signature": "def monthly(self, ctx):" } ] } ],
  "truncated": false }
```

### `inspect`
Zoom on one target: full source, signature, docstring, parent context.
```json
{ "target": {"path": "pkg/mod.py", "name_path": "Revenue/monthly"},
  "include": ["body", "docstring", "parent"] }
```
Returns `source`, `range`, `body_range`, `revision`, `handle`.

### `where`
Declarations of a name across the repo.
```json
{ "name": "monthly", "kind": "method", "budget": 800 }
→ { "matches": [ {"path": "...", "name_path": "Revenue/monthly", "kind": "method",
                  "range": [300, 900], "revision": "ab12…"} ], "truncated": false }
```

### `uses`
Reference sites of a symbol, grouped by kind, with containing symbol.
```json
{ "target": {"path": "pkg/mod.py", "name_path": "Revenue/monthly"} }
→ { "symbol": "...", "revision": "ab12…",
    "refs": [ {"kind": "call", "path": "pkg/report.py", "range": [80, 110],
               "in_symbol": "build_report", "resolved": true} ],
    "unresolved": [ {"kind": "call", "path": "dyn.py", "range": [40, 60],
                     "reason": "dynamic dispatch"} ] }
```

### `impact`
Breadth-first users-of-users, depth- and budget-bounded.
```json
{ "target": {...}, "depth": 3, "budget": 1200 }
→ { "layers": [ [/* direct users */], [/* their users */], ... ],
    "total": 27, "truncated": true, "cursor": "…" }
```

### `search`
Structural pattern search. Two modes:
```json
{ "pattern": "def $F($$$): $$$", "lang": "python", "paths": ["pkg/**"] }   // metavariable mode
{ "query": "(call function: (identifier) @f (#eq? @f \"eval\"))", "lang": "python" }  // tree-sitter query mode
```
Returns matches with ranges, captures, revisions. Read-only.

### `trail` *(M3)*
Ranked, budgeted reading list for a task description: definitions + design
sections, scored by graph proximity and identifier overlap.
```json
{ "task": "add caching to monthly revenue", "budget": 2000 }
→ { "trail": [ {"path": "...", "name_path": "...", "why": "definition of target", "rank": 1},
               {"path": "docs/design.md", "section": "Caching", "why": "governs Revenue/*", "rank": 2} ],
    "truncated": false }
```

### `diagnostics`
Per-file parse status and (optional) check-gate output.
```json
{ "path": "pkg/mod.py" }
→ { "parse": "clean", "error_nodes": [], "last_check": {"status": "passed", "at": 1730000000} }
```

## 3. Write tools

All write tools return a **batch preview** by default:
```json
{ "batch_id": "b_01J…", "apply": false,
  "validation": {"parse": "clean", "error_nodes": [], "scope": "ok"},
  "diff": "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ ... @@",
  "affected": [ {"path": "...", "splices": 1, "bytes_changed": 214} ],
  "warnings": [] }
```
With `apply: true`, the same shape plus `"applied": true` and a `check` block
when a check gate is configured.

### `replace_body`
Replace a symbol's body (default) or whole definition (`include_signature`).
```json
{ "target": {"path": "pkg/mod.py", "name_path": "Revenue/monthly"},
  "code": "return self._cache.get(ctx) or self._compute(ctx)",
  "include_signature": false, "apply": false }
```
The harness re-indents `code` to the target's indentation context. Signature,
decorators, and trailing comments outside the body range are untouched (I1).

### `rename`
Graph-checked, scope-aware rename; cross-file when references resolve.
```json
{ "target": {"path": "pkg/mod.py", "name_path": "Revenue/monthly"},
  "new_name": "monthly_revenue", "apply": false }
```
Preview lists **every** affected site (definition + resolved refs) grouped by
file. Unresolved/dynamic sites are listed under `scope_uncertain` warnings;
with `strict: true` (default) the batch refuses to apply while any affected
file has uncertain sites — the agent must handle them explicitly (I2).

### `insert_adjacent`
Insert code before/after a symbol or statement.
```json
{ "target": {"path": "pkg/mod.py", "name_path": "Revenue/monthly"},
  "position": "before", "code": "@lru_cache(maxsize=None)\n", "apply": false }
```
`position`: `before | after | first_in_body | last_in_body`.

### `delete`
Remove a symbol or node. Always reports dependents first.
```json
{ "target": {...}, "apply": false }
→ preview includes "dependents": [ /* uses sites that will break */ ]
```
`force: true` applies despite dependents (they become the agent's problem,
explicitly); default refuses when dependents exist.

### `text_edit` (escape hatch)
Exact-match text replacement for anything the structural ops can't express
(partial expressions, comments, config files, unindexed files).
```json
{ "path": "pkg/mod.py", "old": "x = calc(a,b)", "new": "x = calc(a, b, tol=1e-9)",
  "replace_all": false, "apply": false }
```
Same uniqueness discipline as structural tools: 0 matches → `unknown_target`;
>1 without `replace_all` → `ambiguous_target` with locations. Result is still
parse-validated when the file is indexed (I5).

### `apply_batch`
Compose heterogeneous edits into one transaction.
```json
{ "edits": [ {"tool": "replace_body", "target": {...}, "code": "..."},
             {"tool": "insert_adjacent", "target": {...}, "position": "after", "code": "..."} ],
  "apply": false }
```
All splices across all files are validated together; overlap ⇒
`overlap_conflict` naming the conflicting pair (I4).

### `undo`
Revert the last applied batch (journal-backed), or a specific `batch_id`.
```json
{ "batch_id": "b_01J…", "apply": true }
```
Undo is itself a validated transaction; it refuses if files changed since the
batch (stale pre-image) and reports the conflict.

### `activate_repo` / `status`
```json
{ "path": "/abs/path/to/repo" }        // activate_repo
{}                                      // status → indexed files, langs, freshness, last check
```

## 4. Worked session

```
1. where("monthly")                          → Revenue/monthly in pkg/mod.py, rev ab12
2. uses(Revenue/monthly)                     → 3 callers; impact(depth 2) → 9 symbols
3. inspect(Revenue/monthly)                  → body + handle h_7 (rev ab12)
4. replace_body(handle h_7, code, apply=false)
                                             → preview: clean parse, 1-file diff
5. replace_body(handle h_7, code, apply=true)
                                             → applied; check gate: pytest passed
6. rename(Revenue/monthly → monthly_revenue, apply=false)
                                             → preview: 4 files, 12 sites, 0 uncertain
7. rename(..., apply=true)                   → applied atomically; check passed
```

If step 5's check fails: report is `check_failed` with output; the agent fixes
forward or calls `undo`. At no point did the model emit a line number, a diff
hunk, or an AST node — only names and code.

## 5. Design rules for the surface

1. **Names and code in, diffs and reports out.** The model never constructs
   byte offsets, line numbers, or tree nodes.
2. **Every refusal is actionable.** Errors carry candidates, locations, or
   re-resolution hints — never a bare "failed".
3. **Reads are cheap by default.** Bodies only on `inspect`; lists are
   budgeted; impact is layered, not dumped.
4. **One transaction model.** Single-tool writes are batches of one; the
   agent learns exactly one apply/preview/undo lifecycle.
5. **Surface stability.** Tool schemas are versioned (`surface: 1`); breaking
   changes bump it and are documented in CHANGELOG.
