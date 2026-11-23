# Glyphon — Edit Engine

Status: draft v0.1 · The heart of the product: addressing, splicing,
transactions, validation. Implements invariants I1–I5 from design.md.

## 1. Address model

Three address forms, in preference order:

1. **Name-path** — `{path, name_path}` where name-path is slash-delimited:
   `Revenue/monthly`. Module qualification comes from `path`; name-path is
   file-local. Overloads/same-name siblings are disambiguated by kind or by
   falling back to form 2/3.
2. **Structural path** — `{path, struct_path}` for unnamed nodes:
   `body[3]/else_clause/return`. Segments are `field_name` (tree-sitter field)
   or `type[index]` (nth named child of that type). Stable *within a revision*.
3. **Handle** — opaque token returned by reads: `h_<base32(revision, node_id)>`.
   Encodes the revision it was minted under; resolution re-derives the node
   from the current tree and verifies identity (see §3).

Resolution never guesses: 0 candidates → `unknown_target`; >1 →
`ambiguous_target` with the full candidate list (I2).

## 2. Resolution algorithm

```
resolve(target, repo):
  file  ← load(path); ensure_indexed(file)          # hash check, re-index if stale (I7)
  tree  ← parser_pool.parse(file)                   # cached per (path, revision)
  if handle:
      (rev, node_id) ← decode(handle)
      if rev ≠ file.sha256: return stale_revision(current_rev, re-resolve hints)
      node ← tree.node_by_id(node_id)               # tree-sitter node ids are stable
      verify node type/range match the mint record  # within a revision, parse is deterministic
  elif name_path:
      candidates ← graph.symbols(file, name_path)   # exact; FTS only for `where` search
      if len ≠ 1: return unknown/ambiguous(candidates)
      node ← tree.descendant_for_byte_range(sym.start_byte, sym.end_byte)
  elif struct_path:
      node ← walk(tree.root, segments)              # field or type[index] per segment
      missing segment → unknown_target(path-so-far)
  return Resolved(node, file, revision)
```

Byte ranges from the graph are cross-checked against the live tree; a mismatch
means the index lagged content — re-index and retry once, then report.

## 3. Reconciliation across edits

The stability problem: every splice shifts byte offsets and can restructure
the tree. Strategy:

- **Within a batch:** addresses are resolved *once*, against the pre-batch
  revision, before any splice is built. Splices are computed in pre-image
  coordinates and applied together — no mid-batch re-resolution needed.
  Overlapping splices are rejected (`overlap_conflict`), so resolution order
  cannot matter.
- **Across batches:** each apply bumps the file revision. Old handles become
  `stale_revision`; the error carries the new revision and re-resolved
  candidates for the same name-path (name-paths usually survive; structural
  paths may not). The agent re-reads only if it needs fresh body content.
- **Name-path durability:** name-paths are semantic, not positional — they
  survive edits elsewhere in the file and edits to the symbol's own body.
  They break only when the symbol is renamed/moved/deleted, which the graph
  records; `stale_revision` hints include "renamed to X" when the journal knows.
- **Tree-sitter incremental parse** (`tree.edit` + reparse with old tree) is
  used for validation speed; node ids from the *new* tree mint the next
  generation of handles.

## 4. Splice mechanics

A splice is `{path, start_byte, end_byte, replacement: bytes}`.

Rules:
- Ranges come from tree-sitter nodes (byte offsets, UTF-8 safe by
  construction). `text_edit` ranges come from exact byte-match of `old`.
- **UTF-8 guard:** replacement must be valid UTF-8; splices must not split a
  codepoint (asserted; tree-sitter ranges never do).
- **Overlap check:** sort splices per file by start_byte; reject any pair with
  intersecting ranges. Adjacent (end == start) is allowed, applied in order.
- **Indentation normalization:** for code-bearing ops (`replace_body`,
  `insert_adjacent`), detect the file's indent unit (language pack +
  observation) and the target context's indent depth; re-indent the snippet's
  lines uniformly. The snippet's *relative* indentation is preserved. First
  line inherits the splice point's column. Tabs/spaces are never mixed by the
  harness.
- **Byte preservation (I1):** the new buffer is
  `pre[:start] + replacement + pre[end:]` composed over sorted splices.
  Property-tested: bytes outside all splice ranges are identical (evaluation.md).
- Comments, decorators, blank lines outside the target node's range are never
  touched. Docstrings *inside* a replaced body are the agent's responsibility
  (they are content); `replace_body` warns when the old body had a docstring
  and the new one doesn't.

## 5. Transaction lifecycle

```
stage(edits, revision_pins):
    resolved ← [resolve(e.target) for e in edits]        # all-or-nothing resolution
    splices  ← build_splices(resolved, edits)             # §4
    buffers  ← apply_to_memory(pre_images, splices)       # nothing on disk yet
    report   ← validate(buffers)                          # §6
    if dry_run: return {batch_id, diff, report, affected}
    if report.failed: return {batch_id, report}           # rejected, nothing staged

apply(batch):
    acquire repo write lock
    re-verify pre-image hashes == staged hashes           # else stale_revision
    write-ahead journal: {batch_id, per-file pre-image bytes, splice log}
    for file: write tmp → fsync → atomic rename
    release lock; re-index touched files; mint new handles
    if check configured: run check gate (timeout from config)
    return {applied: true, check: {status, output}, new_revisions}
```

- **Atomicity (I4):** journal first, then per-file atomic renames. A crash
  mid-apply is recovered on next startup: journal replay restores pre-images
  for any file whose post-image hash doesn't match the journal's expectation.
- **Isolation:** edits stage against a private buffer; the caller's working
  tree is untouched until `apply: true`. (Task-run mode, M3: stage in an
  isolated checkout instead, mirroring the check-gated task loop.)
- **Undo:** journal pre-images, kept for the last N batches (default 20,
  configurable). `undo` is itself a staged+validated transaction; it refuses
  when current content ≠ the batch's post-image (someone edited since) and
  reports the conflicting files.

## 6. Validation pipeline

Per touched file, in order:

1. **Parse:** full reparse of the new buffer (incremental where possible).
   Parse failure ⇒ `syntax_rejected`.
2. **ERROR/MISSING scan:** any `has_error`/`is_missing` node ⇒
   `syntax_rejected` with the offending ranges and the nearest named ancestor
   (so the agent knows *where* its snippet broke).
3. **Structural checks:** name-path uniqueness preserved (no accidental
   duplicate definitions introduced by inserts); for `rename`, the new name
   must not collide in any affected scope (language pack rule).
4. **Scope checks (rename/delete):** recompute resolution for affected refs;
   uncertain sites ⇒ `scope_uncertain` warning list; `strict` mode refuses
   apply while any exist.
5. **Check gate (post-apply, optional):** configured command in the repo root,
   timeout-bounded. Failure ⇒ `check_failed` + captured output; edits stay
   applied (they are syntactically valid) and `undo` is offered.

Validation is identical for dry-run and apply — the preview's report is a
promise about what apply will do (same buffers, same checks).

## 7. Cross-file transactions (rename)

```
rename(target, new_name):
    sym      ← resolve(target)
    sites    ← graph.uses(sym)                       # resolved refs, all files
    uncertain← unresolved refs matching the name in affected scopes
    edits    ← [splice(sym.identifier_range, new_name)] +
               [splice(r.range, new_name) for r in sites]
    batch    ← stage(edits)                          # one transaction, all files
    preview  ← {affected files, sites per file, uncertain list}
```

- String literals / comments containing the old name are **not** renamed
  (they are not refs); the preview lists them as informational matches so the
  agent can decide (docstrings mentioning the API often should change).
- Dynamic dispatch, `getattr`, re-exports: language pack flags these as
  uncertain; strict mode refuses, non-strict applies with explicit warnings.
- Import statements are refs (`kind: import`) and participate automatically.

## 8. Edge cases and policies

| Case | Policy |
|---|---|
| Nested functions / methods with same name | name-path includes full nesting; ambiguity error otherwise |
| Overloads (TS) / conditional defs (Python) | candidates listed; agent picks by range/handle |
| Decorators | outside body range; `replace_body` preserves; `include_signature: true` replaces from first decorator |
| Partial-expression edits | structural path to the expression node, or `text_edit` |
| Comments / formatting intent | never regenerated; `text_edit` is the tool for comment changes |
| Unindexed / non-code files | `text_edit` only; parse validation skipped with explicit flag |
| CRLF files | preserved: splices operate on raw bytes; snippet line endings normalized to the file's convention |
| Generated files | config `extra_ignore`; writes to ignored files require `force` |
| Symlinks escaping repo root | refused (path canonicalization check) |
| Concurrent external edits | pre-image hash re-verification at apply; mismatch ⇒ stale_revision |

## 9. What the engine deliberately does not do

- No auto-formatting, no import sorting, no "helpful" cleanup outside splice
  ranges. I1 is absolute; opinions belong to the repo's own formatter, run by
  the check gate if the user wants it.
- No semantic repair. If the snippet type-checks wrong, that's the check
  gate's report, not a silent rewrite.
- No speculative multi-candidate application. Ambiguity is always an error.
