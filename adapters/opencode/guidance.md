# Driving Glyphon: the navigate → address → edit → validate loop

Glyphon edits code **structurally**: you target a symbol by `name_path`, not by
line number, and every mutation refreshes the code graph and cross-file
resolution. Never emit line numbers or diffs as input — they are outputs
(previews), not addresses.

Activate first: `activate_repo {path}`. One active repo per server process.
`status` before activation returns an honest empty state (`repo: null`, zero
counts), not an error.

## 1. Navigate

Find the target and understand its blast radius before touching anything:

- `where {name}` — where a name is defined across files.
- `outline {path}` — a file's symbols with byte ranges + the file `revision`.
- `search {query}` — identifier search when you only know part of a name.
- `uses {name_path}` — resolved call sites that depend on a symbol.
- `impact {name_path, depth}` — layered users-of-users (default depth 3).

## 2. Address

Pin the exact target by `name_path`:

- `inspect {path, name_path}` — the full symbol record (`body_start`/`body_end`,
  `sig_hash`) plus the file `revision`. This is the address you edit.
- Note the `revision` (sha256 of disk bytes). Pass it back as `revision` on
  `replace_body` to guard against concurrent edits (a mismatch is a `stale_revision`
  refusal, not a silent wrong-target).

## 3. Edit — preview FIRST

`replace_body {path, name_path, code, revision?, indent?, apply=false}`.

- **`apply=false` is the default dry-run.** It returns `{ok, diff,
  bytes_changed, validation}` and mutates **nothing**. Always preview first and
  read the `diff` and `validation` before deciding to apply.
- **`apply=true`** writes atomically (tmp+rename), journals the pre-image, and
  reindexes — resolution is preserved, so a new call you introduce becomes a
  resolved `uses` edge. It returns `{applied, new_revision, batch_id, diff,
  bytes_changed, validation}`.
- **The preview is a promise:** for the same inputs, apply's `diff`,
  `bytes_changed` and `validation` equal the preview's. If the preview is clean,
  the apply will be clean.

## 4. Validate

After an apply, confirm the result:

- `diagnostics {path}` — `parse_errors` (live reparse) and `unresolved` refs.
- `uses {name_path}` — verify a newly introduced call resolved.
- `status` — check `stale` is empty and counts look right.

The validation gate is built into the write path: broken syntax is **never**
applied (`syntax_rejected`), so a successful apply already parses.

## Handling refusals (they are actionable, not fatal)

Every refusal is a structured envelope `{error: {code, message, candidates?}}`
with `isError=true`. Re-read and retry — do not guess:

- `unknown_target` — the `name_path` is absent. Re-run `outline`/`where`/`inspect`
  and use an exact target.
- `ambiguous_target` — more than one match. The envelope attaches `candidates`
  (`path`, `name_path`, `range`); pick the intended one and disambiguate.
- `stale_revision` — the file changed since your pinned `revision`. Re-read for
  the current revision and retry.
- `syntax_rejected` — the replacement body does not parse. The envelope carries
  `validation.errors` byte ranges; fix the `code` and preview again.
- `unindexed_file` — the path is not in the index. Run `activate_repo` or
  `reindex`, then retry.
- `no_active_repo` — you called a read/write tool before `activate_repo`.
  Activate first.

If files changed outside Glyphon, `status` reports them `stale`; run `reindex`
to refresh the graph (resolution preserved) before editing.

## When to undo

`undo {path, apply=false}` reverses the most recent applied edit to a file.

- **Preview first here too:** `apply=false` peeks the journal and returns
  `{ok, revision, error_code}` — the `pre_revision` that *would* be restored —
  without mutating anything.
- `apply=true` restores the pre-image atomically and reindexes.
- Use it when an applied edit parsed and validated but was semantically wrong,
  or you targeted the wrong symbol. Undo refuses `unknown_target` (no history)
  and `stale_revision` (the file changed since the batch) — it will not clobber
  newer work.