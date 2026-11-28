"""Elixir declaration-head check (issue #43, definition-head half).

``elixir._walk`` emits a synthetic ``call`` ref on every def-family clause-head
name so rename rewrites secondary clauses. Those refs resolve as USES edges of
the function itself, so a caller query would report the definition as its own
caller. ``read.uses`` asks this module whether an exact USES span is such a
head; ``head_of`` supplies the def-family rules (guards and default-arg heads),
so only the declaration name node matches and body recursion, guard calls,
captures and qualified callers never do.
"""

from tree_sitter import Tree

from zhao.packs.elixir_resolve import _DEF_KEYWORDS, head_of, module_name_of, text


def is_declaration_head(
    tree: Tree, start: int, end: int, name_path: str
) -> bool:
    """Is the exact span ``start..end`` the name node of a clause declaring
    ``name_path``? Ancestors are inspected, never the whole tree, and the
    enclosing defmodule chain reproduces ``elixir._walk``'s ``module_np``."""
    node = tree.root_node.named_descendant_for_byte_range(start, end)
    if node is None or node.type != "identifier":
        return False
    if (node.start_byte, node.end_byte) != (start, end):
        return False
    def_call = None
    modules: list[str] = []
    parent = node.parent
    while parent is not None:
        if parent.type == "call":
            target = parent.child_by_field_name("target")
            keyword = (
                text(target) if target is not None and target.type == "identifier"
                else ""
            )
            if def_call is None and keyword in _DEF_KEYWORDS:
                def_call = parent
            elif keyword == "defmodule":
                name = module_name_of(parent)
                if name is not None:
                    modules.append(name)
        parent = parent.parent
    if def_call is None:
        return False
    name_node, _head, arity = head_of(def_call)
    if name_node is None or (name_node.start_byte, name_node.end_byte) != (start, end):
        return False
    module_np = ".".join(reversed(modules)) or None
    np = (f"{module_np}/{text(name_node)}/{arity}"
          if module_np else f"{text(name_node)}/{arity}")
    return np == name_path


def delete_line_has_peers(source: bytes, start: int, end: int) -> bool:
    """True when the target's line carries code outside ``start..end``.

    Delete expands to whole lines. A trailing comment (and a bare ``;``)
    still belongs to the target; a second declaration or statement on the
    same line does not and must not be swept away with it (issue #43).
    """
    line_start = source.rfind(b"\n", 0, start) + 1
    nl = source.find(b"\n", end)
    suffix = source[end:len(source) if nl == -1 else nl].split(b"#", 1)[0]
    return bool(source[line_start:start].strip() or suffix.strip(b" \t\r\n;"))