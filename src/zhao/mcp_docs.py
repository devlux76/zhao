"""Agent-facing tool descriptions and server instructions (one place, so the
docs an LLM reads stay consistent across tools). Written for small models:
every argument convention and refusal is spelled out here, not in source."""

INSTRUCTIONS = (
    "Zhao loop: activate_repo(<ABSOLUTE repo path>) -> navigate (outline/where/"
    "uses/impact/search) -> address by name_path (inspect) -> edit with "
    "apply=false PREVIEW first -> apply=true -> validate (diagnostics). "
    "name_path: top-level 'func' / 'Class'; methods and nested defs use '/': "
    "'Class/method', 'outer/inner' ('Class.method' is accepted for Python). "
    "Matching is exact: 'run' is the module-level run, never Box/run. "
    "Concurrency: reading a symbol (inspect/outline) or previewing an edit pins "
    "it for THIS session; apply then refuses stale_revision if anyone changed "
    "that symbol meanwhile (re-read and retry). Edits to OTHER symbols of the "
    "same file never conflict. External edits and new files are picked up "
    "automatically. Keep the batch_id every apply returns: undo {batch_id} "
    "reverts exactly that edit. Refusals are structured {error:{code,message,"
    "detail}}: read detail, fix, retry. Never send line numbers or diffs."
)

_APPLY = (
    "apply=false (default) is a dry-run preview {ok, diff, bytes_changed, "
    "validation} that mutates nothing; apply=true journals the pre-image, writes "
    "atomically and reindexes; returns {applied, new_revision, batch_id, diff, "
    "bytes_changed, validation, new_unresolved?}. new_unresolved lists calls "
    "this write left pointing at nothing (fix them or undo {batch_id})."
)
_PIN = (
    "revision (optional): the file revision OR the target's symbol_revision "
    "from inspect/outline; omitted, the session's own last read/preview of the "
    "target is used, so a concurrent change refuses stale_revision instead of "
    "being overwritten."
)
_VALID = (
    "Python results must COMPILE (CPython), not just parse: empty or "
    "comment-only bodies, bad indentation and classes left empty refuse "
    "syntax_rejected with error.detail 'line L, col C: ... (reason)'."
)

DOCS = {
    "activate_repo": (
        "START HERE. Activate a repository by its ABSOLUTE root path (relative, "
        "empty or '.' paths are refused invalid_path): open, index and add it to "
        "the roots of THIS connection. Indexes git-tracked plus untracked-but-not-"
        "ignored files with a supported extension (.py .ts/.tsx .go .ex/.exs). A "
        "path inside (or containing) a root you already hold is refused "
        "overlapping_root. With several roots active pass root=<absolute path> on "
        "calls. Returns {repo, files, symbols, refs, unresolved, dynamic, external, stale}."
    ),
    "status": (
        "Index counts for the active repo {files, symbols, refs, unresolved "
        "(plain calls that did not resolve), dynamic (attribute/method calls on "
        "values, not statically resolvable), external, stale} plus repo, roots "
        "(THIS connection's roots) and my_batches (batch_ids this session "
        "applied, newest last). Before activation: repo:null and zero counts. "
        "Several roots active and no root given: ambiguous_root."
    ),
    "outline": (
        "Navigate: a file's symbols (def/class, incl. methods as Class/method) "
        "sorted by position: name_path, kind, byte ranges and symbol_revision, "
        "plus the file revision. Module-level variables/constants are not "
        "symbols (edit them with text_edit). Reading pins these symbols for "
        "this session (see replace_body)."
    ),
    "inspect": (
        "Address: one symbol by path + EXACT name_path ('func', 'Class', "
        "'Class/method'; 'Class.method' accepted for Python). Returns its record "
        "with revision (file) and symbol_revision, and pins it for this session. "
        "Refuses unknown_target (error.detail says why) and ambiguous_target."
    ),
    "where": (
        "Navigate: where a name is defined across files (exact name_path or "
        "last-segment match: 'run' also finds Box/run; a bare name also matches "
        "every Mod/name/arity and a bare tail matches dotted modules; exact "
        "matches rank first). Locate a target here, then address it with inspect."
    ),
    "uses": (
        "Navigate: resolved call sites of a name_path ({file, in_symbol, "
        "start_byte, end_byte, target_file, target}). Includes module-qualified "
        "calls (mod.func()), function-local imports and test files. A bare name "
        "matching several definitions returns them all; use target_file/target "
        "to tell them apart, or pass the exact name_path. Instance method calls "
        "(obj.method()) are dynamic and not listed. Elixir includes synthesized "
        "GenServer/gen_statem callback dispatch."
    ),
    "impact": (
        "Navigate: layered users-of-users BFS from a name_path (depth, default "
        "3). Returns layers of dependent name_paths; detailed=true returns "
        "layers of {name_path, file} instead. Gauge blast radius before editing."
    ),
    "search": (
        "Navigate: identifier search over symbol name_paths (case-insensitive, "
        "prefix-aware), ranked by score. limit (default 20, max 200) caps the "
        "hits; path (optional) keeps only files under that repo-relative prefix, "
        "e.g. 'src/'. Use when you know only part of a name."
    ),
    "diagnostics": (
        "Validate: a file's parse_errors (live reparse, plus CPython compile "
        "errors for Python), unresolved refs, dynamic refs and external refs, "
        "with the file revision. Use after an edit to confirm the file compiles "
        "and calls resolve. Read-only."
        " Python syntax uses project.requires-python's minimum or "
        "ZHAO_PYTHON_TARGET, not .python-version. python_validation names the "
        "target and validator; validation_error means the check is incomplete."
    ),
    "reindex": (
        "Rebuild the index incrementally from disk. Rarely needed: every call "
        "already re-indexes files changed, added or removed outside Zhao. "
        "Returns {files, symbols, refs, unresolved, dynamic, external, stale}."
    ),
    "replace_body": (
        "Edit a def/class by name_path. code is EITHER the new body only (no "
        "def line; any common indentation is fine; an existing docstring is "
        "kept unless your code starts with its own) OR the complete definition "
        "starting with its def/class line (and decorators) — use that to change "
        "a signature; the name must stay the same (renames: use rename). "
        "TypeScript/JavaScript: the body may be the whole definition/statement, a braced "
        "block, or a bare statement list; indentation is taken from the original. "
        + _APPLY + " " + _PIN + " " + _VALID
    ),
    "read": (
        "read(path, offset?, limit?): content of ANY repo text file (code, JSON, MD, TXT), "
        "un-numbered and byte-faithful, lines offset..offset+limit-1 (1-based, default 200, "
        "max 2000), plus the file revision to pin a following text_edit. Works on unindexed files."
    ),
    "insert_adjacent": (
        "Edit: insert one or more NEW complete definitions (def/class line "
        "included) before or after a name_path at the same scope. position is "
        "'before' or 'after' (anything else: invalid_position). A body-only "
        "snippet refuses no_definition; an existing name refuses collision. "
        "Blank lines follow PEP 8. " + _APPLY + " " + _PIN + " " + _VALID
    ),
    "delete": (
        "Edit: remove a whole definition by name_path. Resolved callers refuse "
        "has_callers (error.callers); for a method, unresolved obj.method() "
        "calls that may target it also refuse (possible callers, see detail). "
        "Spacing is tidied (PEP 8). " + _APPLY + " " + _PIN + " " + _VALID
    ),
    "text_edit": (
        "Edit escape hatch: exact literal replacement; find must occur EXACTLY "
        "ONCE (0: unknown_target with detail; several: ambiguous_match with "
        "error.occurrences). Works on indexed source files AND on other text "
        "files in the repo (README.md, pyproject.toml, *.json ...; no syntax "
        "check for those). CRLF files stay CRLF. Use it for module-level "
        "constants, imports and docstrings. revision (optional) pins the whole "
        "file. " + _APPLY + " " + _VALID
    ),
    "create_file": (
        "Edit: create a NEW file (path relative to the root; parent directories "
        "are created) with the given content. Refuses collision when the path "
        "already exists (edit existing files with the other tools), "
        "unindexed_file for .git/ or git-ignored paths, and syntax_rejected when "
        "a source file a language pack owns (.py .ts/.tsx .go .ex/.exs) does not "
        "parse. undo {batch_id} deletes the file again. " + _APPLY + " " + _VALID
    ),
    "apply_batch": (
        "Edit: ordered all-or-nothing batch of ops on ONE file; ops re-resolve "
        "against the evolving source, so you can rewrite callers and then delete "
        "the helper in one batch. Each op is {op: 'replace_body'|'insert_adjacent'"
        "|'delete'|'text_edit', plus that tool's args minus path/revision/apply/"
        "check}: replace_body{name_path, code, indent?}, insert_adjacent{name_path,"
        " position, code}, delete{name_path}, text_edit{find, replace}. Unknown op "
        "names or keys, or missing required keys, refuse invalid_op naming the op "
        "index. ANY refusing op refuses the whole batch (error.detail says which). "
        "Moving code to ANOTHER file is not atomic: insert_adjacent/text_edit in the "
        "destination, then delete in the source (two batch_ids; undo both to revert). "
        + _APPLY + " revision (optional) pins the whole file."
    ),
    "rename": (
        "Edit: graph-checked cross-file rename of a definition by name_path plus "
        "every resolved use and import site (incl. mod.func() calls). new_name "
        "must be a valid identifier (invalid_name). Uncertain sites (dynamic "
        "dispatch, obj.method() calls of a method, getattr, re-exports, "
        "shadowing) are listed in uncertainty: strict=true (default) refuses "
        "scope_uncertain; strict=false applies and returns them as warnings. "
        "PREVIEW FIRST (apply=false): {ok, sites, uncertainty, diff, ...}. "
        "apply=true journals every file under ONE batch_id; undo it ONLY with "
        "undo {batch_id} (undo {path} refuses batch_member)."
    ),
    "undo": (
        "Undo an applied edit. Prefer {batch_id} (returned by every apply; "
        "status.my_batches lists yours): restores every file of that batch, "
        "refusing stale_revision (error.detail names the file that changed "
        "since) rather than overwriting newer work. {path} reverts the newest "
        "edit of that file only if THIS session made it (not_owner otherwise) "
        "and it is not part of a multi-file batch (batch_member). apply=false "
        "(default) previews; apply=true restores and reindexes. Returns {ok, "
        "revision, batch_id, path(s)}."
    ),
    "check": (
        "Run the language packs' container checks (local Docker) on repository-"
        "relative files (default: all supported files; TypeScript uses the "
        "oven/bun image). Read-only. Returns pass/fail, image digests, exit "
        "codes, output and mapped diagnostics. Docker missing or not running "
        "refuses check_unavailable. Checks verify syntax/parse validity only, "
        "not types or tests. repo_path may be any local repository."
    ),
}
