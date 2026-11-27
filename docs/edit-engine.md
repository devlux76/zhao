# Zhao — Edit Engine

Status: draft v0.2 · Addressing, splicing, transactions, validation. Implements
invariants I1–I5 ([design.md](design.md)).

## 1. Address model

Three forms, in preference order:
1. **Name-path** `{path, name_path}` — file-local, slash-delimited (`Revenue/
   monthly`); module qualification from `path`.
2. **Structural path** `{path, struct_path}` — unnamed nodes: `body[3]/
   else_clause/return`; segments are `field_name` or `type[index]`. Stable
   within a revision.
3. **Handle** — opaque `h_<base32(revision, node_id)>`; revision-tagged.

Resolution never guesses: 0 ⇒ `unknown_target`; >1 ⇒ `ambiguous_target` with
candidates (I2).

## 2. Resolution algorithm

```
resolve(target, repo):
  file ← load(path); compare hash with index    # stale_revision on mismatch (I6)
  tree ← parser_pool.parse(file)                 # cached per (path, revision)
  if handle:
      (rev, node_id) ← decode(handle)
      if rev ≠ file.sha256: return stale_revision(current_rev, hints)
      node ← tree.node_by_id(node_id); verify type/range vs mint record
  elif name_path:
      candidates ← repo.symbols(file, name_path)
      if len ≠ 1: return unknown/ambiguous(candidates)
      node ← tree.descendant_for_byte_range(sym.start_byte, sym.end_byte)
  elif struct_path:
      node ← walk(tree.root, segments)
  return Resolved(node, file, revision)
```

Structural previews pair indexed ranges with their source hash and return
`stale_revision` when disk bytes differ, including when the caller omits a
revision pin. Run `reindex` and read the target again before retrying. Previews
are read-only. Literal `text_edit` locates its match directly in the live bytes.

## 3. Reconciliation across edits

- **Within a batch:** addresses resolved once against the pre-batch revision;
  splices computed in pre-image coordinates, applied together. Overlaps
  rejected, so resolution order cannot matter.
- **Across batches:** each apply bumps the revision; old handles ⇒
  `stale_revision` with new revision + re-resolved candidates. Name-paths are
  semantic and survive edits; they break only on rename/move/delete (the journal
  records "renamed to X" hints).
- Incremental tree-sitter reparse for validation speed; new-tree node ids mint
  the next handles.

## 4. Splice mechanics

A splice is `{path, start_byte, end_byte, replacement: bytes}`.
- Ranges from tree-sitter nodes (UTF-8 safe); `text_edit` ranges from exact byte
  match. Replacement must be valid UTF-8; no split codepoints.
- **Overlap check:** sort per file by start_byte; reject intersecting pairs;
  adjacent allowed.
- **Indentation normalization:** detect indent unit + target depth; re-indent
  snippet lines uniformly, preserving relative indentation; first line inherits
  the splice column; never mix tabs/spaces.
- **Byte preservation (I1):** new buffer = `pre[:start] + replacement +
  pre[end:]` over sorted splices; property-tested.
- Comments/decorators/blank lines outside the target range untouched; docstring
  inside a replaced body is content (warn if dropped).

## 5. Transaction lifecycle

```
stage(edits, pins):
    resolved ← [resolve(e.target)]               # all-or-nothing
    splices  ← build_splices(resolved, edits)
    buffers  ← apply_to_memory(pre_images, splices)
    report   ← validate(buffers)
    dry_run ⇒ return {batch_id, diff, report, affected}
    report.failed ⇒ return {batch_id, report}    # nothing staged
apply(batch):
    if requested container check of staged bytes fails: return check_failed
    acquire write lock; re-verify pre-image hashes (else stale_revision)
    write-ahead journal {batch_id, pre-images, splice log, check image digests}
    per file: tmp → fsync → atomic rename
    release lock; re-index; mint handles
    return {applied: true, check, new_revisions}
```

- **Atomicity (I4):** journal first, then atomic renames; crash recovery replays
  pre-images on next startup.
- **Isolation:** edits stage in private buffers; caller's tree untouched until
  `apply: true`. Task-run mode (M4) stages in an isolated checkout.
- **Undo:** journal pre-images (last N batches, default 20); `undo` is itself a
  validated transaction; refuses when current content ≠ batch post-image.

## 6. Validation pipeline

Per touched file: (1) full reparse ⇒ `syntax_rejected` on failure; (2) ERROR/
MISSING scan ⇒ located ranges + nearest named ancestor; (3) structural checks
(name-path uniqueness, rename collision); (4) scope checks (rename/delete) ⇒
`scope_uncertain` list, strict refuses. Dry-run and apply run the same
in-process validation. When requested on apply, the container gate checks the
proposed source snapshot before writing. Failure returns `check_failed` with
the check result and leaves the worktree and journal untouched.

## 7. Cross-file rename

```
rename(target, new_name):
    sym ← resolve; sites ← repo.uses(sym); uncertain ← unresolved matching refs
    edits ← [splice(sym.identifier_range)] + [splice(r.range) for r in sites]
    batch ← stage(edits)                          # one transaction, all files
```
String literals/comments not renamed (listed informationally). Dynamic dispatch
/ re-exports flagged uncertain; strict refuses, non-strict warns. Imports are
refs and participate.

## 8. Edge cases

| Case | Policy |
|---|---|
| Same-name nested defs | full nesting in name-path; ambiguity error otherwise |
| Overloads / conditional defs | candidates listed; pick by range/handle |
| Decorators | outside body; preserved; `include_signature` replaces from first decorator |
| Partial-expression edits | structural path or text_edit |
| Comments / formatting | never regenerated; text_edit for comment changes |
| Unindexed / non-code files | text_edit only; parse validation flagged skipped |
| CRLF | preserved; snippet line endings normalized to file convention |
| Generated files | config ignore; writes require force |
| Symlinks escaping repo | refused (canonicalization check) |
| Concurrent external edits | pre-image hash re-verification at apply |

## 9. What it deliberately does not do

No auto-formatting/import-sorting/cleanup outside splice ranges (I1 absolute).
No semantic repair (check gate reports, never silent rewrite). No speculative
multi-candidate application (ambiguity is always an error).

## 10. Related

- [tool-surface.md](tool-surface.md) — the API wrapping these mechanics.
- [storage.md](storage.md) — resolution against the graph.
- [language-packs.md](language-packs.md) — scope and rename rules.
- [design.md](design.md) — invariants I1–I5, policies P1–P3.
