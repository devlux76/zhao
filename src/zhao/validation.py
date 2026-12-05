"""Whole-file syntax validation and target-aware diagnostic metadata."""

from dataclasses import dataclass
from pathlib import Path

from zhao.edit_guard import compile_errors, is_python, new_compile_errors
from zhao.packs import pack_for_path, parse_source
from zhao.python_target import TargetError, validator_for


@dataclass(frozen=True)
class Range:
    """Byte range of a validation error (spike Validation shape)."""

    start_byte: int
    end_byte: int


@dataclass(frozen=True)
class Validation:
    ok: bool
    errors: list[Range]
    python: dict | None = None
    error_code: str | None = None
    reason: str | None = None

def validate(source: bytes, path: str, pre: bytes | None = None, *, root: Path | None = None) -> Validation:
    """Tolerant reparse, then require the whole Python post-image to pass
    the declared minimum; existing failures never disable the target gate."""
    pack = pack_for_path(path)
    if pack is None:
        return Validation(ok=True, errors=[])  # plain text (README, toml ...): no grammar (#170)
    validator = None
    if is_python(path):
        try:
            validator = validator_for(root or Path.cwd())
        except TargetError as exc:
            return Validation(False, [], exc.info, exc.code, str(exc))
    tree = parse_source(pack, path, source)
    errors: list[Range] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            errors.append(Range(node.start_byte, node.end_byte))
        stack.extend(node.children)
    if not errors and validator:
        try:
            errors = [Range(a, b) for a, b in new_compile_errors(path, pre, source, validator=validator)]
        except TargetError as exc:
            return Validation(False, [], exc.info, exc.code, str(exc))
    errors.sort(key=lambda r: (r.start_byte, r.end_byte))
    try:
        reason = validator.error(source, path) if validator and errors else None
    except TargetError as exc:
        return Validation(False, [], exc.info, exc.code, str(exc))
    return Validation(not errors, errors, validator.info if validator else None,
                      reason=str(reason.msg) if reason else None)


def syntax_detail(path: str, source: bytes, validation: Validation) -> str | None:
    """'line L, col C: <source line>' for the first error (bytes are opaque to agents)."""
    if validation.reason and not validation.errors:
        return validation.reason
    if validation.ok or not validation.errors:
        return None
    off = validation.errors[0].start_byte
    line = source.count(b"\n", 0, off) + 1
    ls = source.rfind(b"\n", 0, off) + 1
    le = source.find(b"\n", off)
    text = source[ls : le if le != -1 else len(source)].decode("utf-8", "replace")
    detail = f"line {line}, col {off - ls + 1}: {text.strip()[:120]}"
    reason = validation.reason
    return f"{detail} ({reason})" if reason else detail


def source_diagnostics(source: bytes | None, path: str, root: Path) -> dict:
    """Live parse ranges and the selected Python syntax validator."""
    python_info = None
    target_error = None
    validator = None
    if is_python(path):
        try:
            validator = validator_for(root)
            python_info = validator.info
        except TargetError as exc:
            python_info = exc.info
            target_error = {'code': exc.code, 'detail': str(exc)}
    parse_errors: list[dict] = []
    pack = pack_for_path(path)
    if pack is not None and source is not None:
        tree = pack.parse(source)

        def scan(node) -> None:
            if node.type == "ERROR" or node.is_missing:
                parse_errors.append(
                    {
                        "start_byte": node.start_byte,
                        "end_byte": node.end_byte,
                        "type": node.type,
                    }
                )
            for ch in node.children:
                scan(ch)

        scan(tree.root_node)
        if not parse_errors and validator:  # tree-sitter tolerates what CPython rejects
            try:
                parse_errors.extend({"start_byte": a, "end_byte": b, "type": "COMPILE"}
                                    for a, b in compile_errors(path, source, validator=validator))
            except TargetError as exc:
                target_error = {'code': exc.code, 'detail': str(exc)}
    result = {"parse_errors": parse_errors}
    if python_info is not None:
        result['python_validation'] = python_info
    if target_error:
        result['validation_error'] = target_error
    return result
