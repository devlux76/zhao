"""Internal AST helpers for graph-checked rename (M3.3, m3.md §3.3).

Pure reads: the site set comes from the GRAPH (resolved USES edges) plus the
pack's own parse tree for IDENTIFIER byte ranges — never from text search.
This module stays under the repository's 500-line rule by holding only the
range-extraction primitives; ``zhao.rename`` owns the policy/transaction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Tree

from zhao.packs import pack_for_path, parse_source


@dataclass(frozen=True)
class ImportBinding:
    """One from-import source-name identifier with its binding metadata.

    ``start_byte``/``end_byte`` span the SOURCE name (the original export),
    NOT the bound alias — aliases stay untouched on rename (m3.md §3.3).
    """

    file: str
    start_byte: int
    end_byte: int
    bound_name: str
    source_name: str
    module: str
    module_level: bool


def whole_word_ranges(source: bytes, name: str) -> list[tuple[int, int]]:
    """Ascending whole-word identifier ranges of ``name`` in ``source``.

    Same boundary rule as the independent test oracles: not preceded or
    followed by [A-Za-z0-9_], so ``use_add`` never yields ``add``. Matches in
    strings/comments are included deliberately — over-flagging is acceptable
    for the uncertainty scan, under-flagging is not (m3.md §3.3 P2).
    """
    if not name:
        return []
    pat = re.compile(
        rb"(?<![A-Za-z0-9_])" + re.escape(name.encode("utf-8")) + rb"(?![A-Za-z0-9_])"
    )
    return [(m.start(), m.end()) for m in pat.finditer(source)]


def _text(node) -> str:
    return node.text.decode("utf-8", "replace")


def enclosing_symbol(byte: int, symbols: list[dict]) -> str | None:
    """Innermost stored symbol name_path containing ``byte`` (or None)."""
    for s in symbols:
        if s["start_byte"] <= byte < s["end_byte"]:
            return s["name_path"]
    return None


def definition_range(source: bytes, path: str, sym: dict, old_name: str) -> tuple[int, int]:
    """Byte range of the definition's NAME identifier (not the whole def).

    The stored ``sym['start_byte']`` is the whole definition (incl. decorators
    / export wrappers), so reparse the file and walk to the name field of the
    declaration node beginning there. Falls back to the symbol start span
    only for an unrecognised/incomplete declaration.
    """
    pack = pack_for_path(path)
    tree = parse_source(pack, path, source)
    target = sym["start_byte"]

    rng = pack.definition_name_range(tree, target)
    return rng if rng is not None else (target, target + len(old_name.encode("utf-8")))


def reference_name_range(tree: Tree, start: int, end: int, old: bytes) -> tuple[int, int] | None:
    """Select the referenced identifier from the exact AST node of a USES edge."""
    node = tree.root_node.named_descendant_for_byte_range(start, end)
    if node is None or (node.start_byte, node.end_byte) != (start, end):
        return None
    if node.type == "unary_operator":  # Elixir @attribute or &function/arity
        operator = node.child_by_field_name("operator")
        operand = node.child_by_field_name("operand")
        if operator is None or operand is None:
            return None
        if operator.type == "@" and operand.type == "identifier":
            return (start, end) if node.text == old else None
        if operator.type != "&" or operand.type != "binary_operator":
            return None
        operator = operand.child_by_field_name("operator")
        if operator is None or operator.type != "/":
            return None
        node = operand.child_by_field_name("left")
        if node is None:
            return None
    if node.type == "call":
        node = node.child_by_field_name("function") or node.child_by_field_name("target")
    elif node.type == "call_expression":
        node = node.child_by_field_name("function")
    elif node.type == "new_expression":
        node = node.child_by_field_name("constructor")
    if node is None:
        return None
    property_field = {
        "attribute": "attribute",
        "member_expression": "property",
        "selector_expression": "field",
        "dot": "right",
    }.get(node.type)
    if property_field is not None:
        node = node.child_by_field_name(property_field)
    if (
        node is not None
        and node.type in ("identifier", "field_identifier", "property_identifier")
        and node.text == old
    ):
        return node.start_byte, node.end_byte
    return None


def import_bindings(file: str, source: bytes, symbols: list[dict]) -> list[ImportBinding]:
    """All from-import source-name identifiers of one file, with metadata.

    Python ``from m import a as b`` yields the range of ``a`` with bound name
    ``b``; TypeScript named/default imports are handled the same way. The
    module-level flag lets the caller distinguish re-export bindings and
    module-scope collisions from function-local imports.
    """
    pack = pack_for_path(file)
    tree = parse_source(pack, file, source)
    return [
        ImportBinding(
            file, name.start_byte, name.end_byte, bound, _text(name), module,
            enclosing_symbol(statement_start, symbols) is None,
        )
        for name, bound, module, statement_start in pack.rename_import_sites(tree)
        if bound
    ]


def module_bound_names(file: str, source: bytes, imports: list[ImportBinding]) -> set[str]:
    """Module-scope bindings (def/assignment/import) of one file.

    ``analyze_bindings`` deliberately excludes module-level imports from its
    binding maps (they are resolution step-2 material), so the import bound
    names are unioned back in here for the M3.3 collision rule.
    """
    pack = pack_for_path(file)
    tree = parse_source(pack, file, source)
    b = pack.analyze(tree).bindings
    names = set(b.module_defs) | set(b.module_other)
    names.update(imp.bound_name for imp in imports if imp.module_level)
    return names
