"""Additional read and write tools for the shared MCP server.

Registered onto the SAME ``MCPServer`` instance that serves stdio, so stdio and
streamable-HTTP are byte-identical by construction. Kept in this module so
``mcp_server.py`` (the server factory + transport entry) stays under the
repository's 500-line rule.

Every tool mirrors replace_body's discipline: PREVIEW FIRST (``apply=false``
is the default), structural revision gate + whole-file validation in the
library, journal-first atomic write + one reindex on apply. Bytes
(``new_source`` / ``new_sources``) are NEVER shipped over the wire; refusals
carry their attachments INSIDE ``error`` (candidates / callers / occurrences /
uncertainty), and ``syntax_rejected`` keeps its top-level validation sibling.
"""

from __future__ import annotations

from dataclasses import asdict

from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, ToolAnnotations

from zhao import container_check
from zhao import rename as rename_lib
from zhao import write
from zhao.paths import OutsideRepoError, resolve_target


def check_block(result: container_check.CheckResult | None) -> dict:
    return {"check": asdict(result)} if result is not None else {}


def _write_envelope(res, applied: bool, ok, val, refusal, written=None) -> CallToolResult:
    """Shared preview/apply wire envelope for the single-file write ops."""
    if applied:
        if not res.applied:
            return refusal(res)
        payload = {
            "applied": True, "new_revision": res.new_revision,
            "batch_id": res.batch_id, "diff": res.diff,
            "bytes_changed": res.bytes_changed, "validation": val(res.validation),
            **check_block(res.check),
        }
        if written is not None:
            payload["path"] = str(written)
        return ok(payload)
    if not res.ok:
        return refusal(res)
    return ok({
        "ok": True, "diff": res.diff, "bytes_changed": res.bytes_changed,
        "validation": val(res.validation),
    })


def register_surface(
    server,
    *,
    active_or_refusal,
    no_active,
    ok,
    err,
    val,
    write_refusal,
) -> None:
    """Attach tools to the same server used by both MCP transports."""

    @server.tool(
        name="check",
        annotations=ToolAnnotations(read_only_hint=True),
        description=(
            "Check repository-relative files (or all tracked supported files if omitted) "
            "using local Docker images. Read-only. Returns pass/fail, image digests, "
            "exit codes, output and mapped diagnostics. No active repo required. "
            "Trusted-local stdio: repo_path may be any local repository (not bounded "
            "by activation); HTTP is not yet a supported release surface for this "
            "tool. Built-in specs verify syntax/parse validity only, not typechecking "
            "or tests."
        ),
        structured_output=False,
    )
    def check(repo_path: str, files: list[str] | None = None) -> CallToolResult:
        return ok(asdict(container_check.check_repo(repo_path, files)))

    @server.tool(
        name="insert_adjacent",
        description=(
            "Edit: insert a NEW full definition (def/class line included) before "
            "or after a name_path at the same scope. Zhao loop: navigate with "
            "outline/where, address with inspect, then PREVIEW FIRST with "
            "apply=false (default) — {ok, diff, bytes_changed, validation}, no "
            "mutation. apply=true journals the pre-image, writes atomically and "
            "reindexes; returns {applied, new_revision, batch_id, diff, "
            "bytes_changed, validation}. Refusals (collision, unknown_target, "
            "ambiguous_target, stale_revision, syntax_rejected, unindexed_file) "
            "are structured and actionable — re-read and retry. Validate after "
            "with diagnostics. Pin revision to guard concurrent edits."
        ),
        structured_output=False,
    )
    def insert_adjacent(
        ctx: Context,
        path: str,
        name_path: str,
        position: str,
        code: str,
        revision: str | None = None,
        apply: bool = False,
        check: bool = False,
        root: str | None = None,
    ) -> CallToolResult:
        repo, refusal = active_or_refusal(ctx, root)
        if refusal is not None:
            return refusal
        try:
            rel, target = resolve_target(repo.root, path)
        except OutsideRepoError:
            return err("outside_active_root")
        if apply:
            res = write.apply_insert_adjacent(
                repo, rel, name_path, position, code, revision, check=check
            )
        else:
            res = write.preview_insert_adjacent(
                repo, rel, name_path, position, code, revision
            )
        return _write_envelope(res, apply, ok, val, write_refusal, written=target)

    @server.tool(
        name="delete",
        description=(
            "Edit: remove a whole definition by name_path. Zhao loop: navigate "
            "with outline/where/uses, then PREVIEW FIRST with apply=false (the "
            "default) — {ok, diff, bytes_changed, validation}, no mutation; "
            "resolved callers refuse with has_callers (error.callers lists them — "
            "rename/migrate them first). apply=true journals, writes atomically "
            "and reindexes; returns {applied, new_revision, batch_id, diff, "
            "bytes_changed, validation}. Other refusals (unknown_target, "
            "ambiguous_target, stale_revision, syntax_rejected, unindexed_file) "
            "are actionable — re-read and retry. Validate after with diagnostics."
        ),
        structured_output=False,
    )
    def delete(
        ctx: Context,
        path: str,
        name_path: str,
        revision: str | None = None,
        apply: bool = False,
        check: bool = False,
        root: str | None = None,
    ) -> CallToolResult:
        repo, refusal = active_or_refusal(ctx, root)
        if refusal is not None:
            return refusal
        try:
            rel, target = resolve_target(repo.root, path)
        except OutsideRepoError:
            return err("outside_active_root")
        if apply:
            res = write.apply_delete(repo, rel, name_path, revision, check=check)
        else:
            res = write.preview_delete(repo, rel, name_path, revision)
        return _write_envelope(res, apply, ok, val, write_refusal, written=target)

    @server.tool(
        name="text_edit",
        description=(
            "Edit engine escape hatch: exact literal byte replacement (find must "
            "occur EXACTLY ONCE in the file). No structural addressing — use "
            "replace_body/insert_adjacent/delete when you have a name_path. "
            "Zhao loop: read the file first, PREVIEW with apply=false (the "
            "default) — {ok, diff, bytes_changed, validation}, no mutation. "
            "apply=true journals, writes atomically and reindexes; returns "
            "{applied, new_revision, batch_id, diff, bytes_changed, validation}. "
            "With revision omitted the gate is the INDEXED revision, so an "
            "external edit since indexing refuses stale_revision; pin a "
            "revision to compare the live bytes instead. "
            "Refusals (unknown_target, ambiguous_match with error.occurrences, "
            "stale_revision, syntax_rejected, unindexed_file) are actionable — "
            "re-read and retry. Validate after with diagnostics."
        ),
        structured_output=False,
    )
    def text_edit(
        ctx: Context,
        path: str,
        find: str,
        replace: str,
        revision: str | None = None,
        apply: bool = False,
        check: bool = False,
        root: str | None = None,
    ) -> CallToolResult:
        repo, refusal = active_or_refusal(ctx, root)
        if refusal is not None:
            return refusal
        try:
            rel, target = resolve_target(repo.root, path)
        except OutsideRepoError:
            return err("outside_active_root")
        if apply:
            res = write.apply_text_edit(repo, rel, find, replace, revision, check=check)
        else:
            res = write.preview_text_edit(repo, rel, find, replace, revision)
        return _write_envelope(res, apply, ok, val, write_refusal, written=target)

    @server.tool(
        name="apply_batch",
        description=(
            "Edit: ordered all-or-nothing batch of single-file ops on ONE path. "
            "Each op is {op: replace_body|insert_adjacent|delete|text_edit, "
            "...args minus path/revision/apply}; ops re-resolve against the "
            "evolving intermediate source. Zhao loop: PREVIEW FIRST with "
            "apply=false (the default) — {ok, diff, bytes_changed, validation}, "
            "no mutation; ANY refusing op refuses the WHOLE batch with zero "
            "mutation. apply=true makes ONE journal entry, ONE atomic write and "
            "ONE reindex; returns {applied, new_revision, batch_id, diff, "
            "bytes_changed, validation}. Refusals (empty_batch, batch_conflict, "
            "unknown_target, has_callers, ambiguous_match, stale_revision, "
            "syntax_rejected, unindexed_file) are actionable — re-read and retry."
        ),
        structured_output=False,
    )
    def apply_batch(
        ctx: Context,
        path: str,
        ops: list[dict],
        revision: str | None = None,
        apply: bool = False,
        check: bool = False,
        root: str | None = None,
    ) -> CallToolResult:
        repo, refusal = active_or_refusal(ctx, root)
        if refusal is not None:
            return refusal
        try:
            rel, target = resolve_target(repo.root, path)
        except OutsideRepoError:
            return err("outside_active_root")
        if apply:
            res = write.apply_batch(repo, rel, ops, revision, check=check)
        else:
            res = write.preview_batch(repo, rel, ops, revision)
        return _write_envelope(res, apply, ok, val, write_refusal, written=target)

    @server.tool(
        name="rename",
        description=(
            "Edit: graph-checked cross-file rename of a definition by name_path "
            "PLUS all resolved USES/import sites (never text search). Zhao "
            "loop: navigate with where/uses/impact, then PREVIEW FIRST with "
            "apply=false (the default) — {ok, sites, uncertainty, diff, "
            "bytes_changed, candidates}; sites are exact identifier ranges. "
            "Scope uncertainty (dynamic dispatch, getattr, re-exports, "
            "shadowing) is collected over affected files: strict=true (the "
            "default) refuses with scope_uncertain and error.uncertainty; "
            "strict=false previews/applies with explicit warnings. apply=true "
            "journals every affected file under ONE batch_id, writes atomically "
            "and reindexes once; returns {applied, batch_id, new_revisions, "
            "sites, warnings, uncertainty, diff, bytes_changed, candidates}. "
            "Undo the whole batch with undo {batch_id, apply:true}. Refusals "
            "(collision, stale_revision, syntax_rejected, unknown_target, "
            "ambiguous_target, unindexed_file, write_failed) are actionable — "
            "re-read and retry. No bytes are shipped."
        ),
        structured_output=False,
    )
    def rename(
        ctx: Context,
        path: str,
        name_path: str,
        new_name: str,
        revision: str | None = None,
        strict: bool = True,
        apply: bool = False,
        check: bool = False,
        root: str | None = None,
    ) -> CallToolResult:
        repo, refusal = active_or_refusal(ctx, root)
        if refusal is not None:
            return refusal
        try:
            rel, _target = resolve_target(repo.root, path)
        except OutsideRepoError:
            return err("outside_active_root")
        if apply:
            res = rename_lib.apply_rename(
                repo, rel, name_path, new_name, revision, strict, check=check
            )
            if not res.applied:
                return err(
                    res.error_code, candidates=res.candidates or None,
                    uncertainty=res.uncertainty or None, check=res.check,
                )
            return ok({
                "applied": True, "batch_id": res.batch_id,
                "new_revisions": res.new_revisions, "sites": res.sites,
                "warnings": res.warnings, "uncertainty": res.uncertainty,
                "diff": res.diff, "bytes_changed": res.bytes_changed,
                "candidates": res.candidates,
                "path": str(repo.root / rel),
                "paths": {f: str(repo.root / f) for f in res.new_revisions},
                **check_block(res.check),
            })
        res = rename_lib.preview_rename(
            repo, rel, name_path, new_name, revision, strict
        )
        if not res.ok:
            return err(
                res.error_code, candidates=res.candidates or None,
                uncertainty=res.uncertainty or None,
            )
        return ok({
            "ok": True, "sites": res.sites, "uncertainty": res.uncertainty,
            "diff": res.diff, "bytes_changed": res.bytes_changed,
            "candidates": res.candidates,
        })
