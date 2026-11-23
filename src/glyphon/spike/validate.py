"""M0 spike validate: reparse and scan for ERROR/MISSING nodes (I5).

Contract: docs/specs/m0.md §4. ok == no ERROR/MISSING nodes; errors are
their byte ranges. Range is imported from parser (one-way dependency).
"""

from dataclasses import dataclass

from glyphon.spike.parser import Range, parse


@dataclass(frozen=True)
class Validation:
    ok: bool
    errors: list[Range]


def validate(source: bytes) -> Validation:
    """Reparse source; ok=False with ERROR/MISSING node ranges if any (I5)."""
    tree = parse(source)
    errors: list[Range] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            errors.append(Range(node.start_byte, node.end_byte))
        stack.extend(node.children)
    errors.sort(key=lambda r: (r.start_byte, r.end_byte))
    return Validation(ok=not errors, errors=errors)
