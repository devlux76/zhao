"""Pack-side tree-sitter ranges for graph-checked rename."""

from collections.abc import Iterator

from tree_sitter import Node, Tree

from zhao.packs import RenameImportSite


def definition_at(node: Node, byte: int, kinds: tuple[str, ...]) -> Node | None:
    if node.start_byte == byte and node.type in kinds:
        return node
    for child in node.children:
        found = definition_at(child, byte, kinds)
        if found is not None:
            return found
    return None


def name_range(node: Node | None) -> tuple[int, int] | None:
    name = node.child_by_field_name("name") if node is not None else None
    return (name.start_byte, name.end_byte) if name is not None else None


def reference_name(
    node: Node,
    callee_fields: dict[str, tuple[str, ...]],
    members: dict[str, str],
    idents: tuple[str, ...],
) -> Node | None:
    """Walk a USES node's callee/member chain down to the referenced identifier.

    ``callee_fields``: call-node type -> fields tried in order for the callee.
    ``members``: member-access type -> its property field.
    ``idents``: node types that name the referenced symbol.
    """
    fields = callee_fields.get(node.type)
    if fields is not None:
        callee = None
        for field in fields:
            callee = node.child_by_field_name(field)
            if callee is not None:
                break
        node = callee
    if node is None:
        return None
    if node.type in members:
        node = node.child_by_field_name(members[node.type])
    if node is not None and node.type in idents:
        return node
    return None


def python_definition_name_range(
    tree: Tree, byte: int, kinds: tuple[str, ...]
) -> tuple[int, int] | None:
    node = definition_at(tree.root_node, byte, (*kinds, "decorated_definition"))
    if node is not None and node.type == "decorated_definition":
        node = node.child_by_field_name("definition") or next(
            (child for child in node.children if child.type in kinds), None
        )
    return name_range(node)


def typescript_definition_name_range(
    tree: Tree, byte: int, lexical_kinds: tuple[str, ...]
) -> tuple[int, int] | None:
    # These are the declaration kinds supported by the existing rename path.
    kinds = (
        "function_declaration", "class_declaration", "method_definition",
        "interface_declaration", "type_alias_declaration", *lexical_kinds,
    )
    node = definition_at(tree.root_node, byte, (*kinds, "export_statement"))
    if node is not None and node.type == "export_statement":
        node = node.child_by_field_name("declaration") or next(
            (child for child in node.children if child.type in kinds), None
        )
    if node is not None and node.type in lexical_kinds:
        node = next((child for child in node.children if child.type == "variable_declarator"), None)
    return name_range(node)


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _import_statements(node: Node, kind: str) -> Iterator[Node]:
    if node.type == kind:
        yield node
        return
    for child in node.children:
        yield from _import_statements(child, kind)


def python_rename_import_sites(tree: Tree) -> Iterator[RenameImportSite]:
    for stmt in _import_statements(tree.root_node, "import_from_statement"):
        mod = stmt.child_by_field_name("module_name")
        module = _text(mod) if mod is not None else ""
        for child in stmt.children:
            if child == mod:
                continue
            if child.type == "aliased_import":
                name = child.child_by_field_name("name")
                alias = child.child_by_field_name("alias")
                if name is not None:
                    yield name, _text(alias or name), module, stmt.start_byte
            elif child.type == "dotted_name":
                yield child, _text(child), module, stmt.start_byte


def typescript_module_string(src: Node | None) -> str:
    """The source string literal WITHOUT quotes (m1.2.md §3)."""
    if src is None:
        return ""
    for child in src.children:
        if child.type == "string_fragment":
            return _text(child)
    return _text(src).strip("\"'")


def typescript_rename_import_sites(tree: Tree) -> Iterator[RenameImportSite]:
    for stmt in _import_statements(tree.root_node, "import_statement"):
        src = stmt.child_by_field_name("source")
        module = typescript_module_string(src)
        if not module and src is not None:
            module = _text(src).strip("\"'")
        clause = next((child for child in stmt.children if child.type == "import_clause"), None)
        if clause is None:
            continue
        for child in clause.children:
            if child.type == "identifier":  # default import
                yield child, _text(child), module, stmt.start_byte
            elif child.type == "named_imports":
                for spec in child.children:
                    if spec.type == "import_specifier":
                        name = spec.child_by_field_name("name")
                        alias = spec.child_by_field_name("alias")
                        if name is not None:
                            yield name, _text(alias or name), module, stmt.start_byte
