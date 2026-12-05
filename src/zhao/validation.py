"""Language-neutral whole-file syntax validation through the public pack SDK."""

from pathlib import Path
from typing import Any

from zhao import plugins
from zhao.plugins import PackRegistry


def _collect_syntax_errors(node: Any, out: list[dict[str, Any]]) -> None:
    if node is None:
        return
    stack = [node]
    while stack:
        current = stack.pop()
        if current is None:
            continue
        if current.type == "ERROR" or current.is_missing:
            out.append(
                {
                    "start_byte": current.start_byte,
                    "end_byte": current.end_byte,
                    "type": current.type,
                }
            )
        # Push right-to-left so children pop in document order.
        for child in reversed(list(current.children)):
            stack.append(child)


def validate_bytes(
    rel: str,
    data: bytes,
    *,
    pack_registry: PackRegistry | None = None,
    root: Path | None = None,
    tree: Any = None,
) -> dict[str, Any]:
    """Validate ``data`` via the active pack for ``rel``; skip if unclaimed."""
    reg = plugins.registry() if pack_registry is None else pack_registry
    pack = plugins.pack_for_path(rel, reg)
    if pack is None:
        return {"ok": True, "skipped": True, "errors": []}
    tree = pack.parse(rel, data) if tree is None else tree
    errors: list[dict[str, Any]] = []
    _collect_syntax_errors(tree.root_node, errors)
    extra = dict(pack.validate_source(str(root or Path.cwd()), rel, data) or {})
    extra_errors = extra.pop("errors", [])
    extra_ok = extra.pop("ok", True)
    errors.extend(extra_errors)
    return {**extra, "ok": not errors and bool(extra_ok), "skipped": False, "errors": errors}


