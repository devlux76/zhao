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

import keyword
import re
from dataclasses import asdict

from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, ToolAnnotations

from zhao import container_check
from zhao import rename as rename_lib
from zhao import write
from zhao import write_create
from zhao.mcp_docs import DOCS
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


def _bad_new_name(rel: str, name_path: str, new_name: str) -> str | None:
    """Why new_name cannot be a rename target, or None. Per language: Elixir
    takes dotted module names and ?/! function suffixes, TS/JS allows $."""
    if rel.endswith((".ex", ".exs")):
        ok = bool(new_name) and all(
            re.fullmatch(r"[A-Za-z_]\w*[?!]?", seg) for seg in new_name.split(".")
        )
    elif rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mts", ".cts")):
        ok = re.fullmatch(r"[A-Za-z_$][\w$]*", new_name) is not None
    else:
        ok = new_name.isidentifier() and not (
            rel.endswith((".py", ".pyi")) and keyword.iskeyword(new_name)
        )
    if not ok:
        return f"{new_name!r} is not a valid identifier (or is a keyword)"
    if new_name == name_path.rsplit("/", 1)[-1]:
        return f"{name_path} is already named {new_name!r}: nothing to rename"
    return None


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
        description=DOCS["check"],
        structured_output=False,
    )
    def check(repo_path: str, files: list[str] | None = None) -> CallToolResult:
        result = container_check.check_repo(repo_path, files)
        if not result.checks and result.error and "docker" in result.error.lower():
            # #189: Docker missing/stopped is not a failed check of the code.
            return err("check_unavailable", detail=result.error[:500])
        return ok(asdict(result))

    @server.tool(
        name="insert_adjacent",
        description=DOCS["insert_adjacent"],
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
        description=DOCS["delete"],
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
        description=DOCS["text_edit"],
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
        name="create_file",
        description=DOCS["create_file"],
        structured_output=False,
    )
    def create_file(
        ctx: Context,
        path: str,
        content: str,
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
            res = write_create.apply_create_file(repo, rel, content, check=check)
        else:
            res = write_create.preview_create_file(repo, rel, content)
        return _write_envelope(res, apply, ok, val, write_refusal, written=target)

    @server.tool(
        name="apply_batch",
        description=DOCS["apply_batch"],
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
        description=DOCS["rename"],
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
        bad = _bad_new_name(rel, name_path, new_name)
        if bad is not None:
            return err("invalid_name", detail=bad)
        if apply:
            res = rename_lib.apply_rename(
                repo, rel, name_path, new_name, revision, strict, check=check
            )
            if not res.applied:
                return err(
                    res.error_code, candidates=res.candidates or None,
                    uncertainty=res.uncertainty or None, check=res.check,
                    validation=res.validation if res.validation.python else None, detail=res.validation.reason,
                )
            return ok({
                "applied": True, "batch_id": res.batch_id,
                "new_revisions": res.new_revisions, "sites": res.sites,
                "validation": val(res.validation),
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
                validation=res.validation if res.validation.python else None, detail=res.validation.reason,
            )
        return ok({
            "ok": True, "sites": res.sites, "uncertainty": res.uncertainty,
            "validation": val(res.validation),
            "diff": res.diff, "bytes_changed": res.bytes_changed,
            "candidates": res.candidates,
        })
