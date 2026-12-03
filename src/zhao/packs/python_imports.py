"""Python import extraction (``import a.b as c`` / ``from m import x``), split
out of zhao.packs.python (500-line rule). ``analyze_imports`` yields the byte
ranges the resolver uses to scope imports (m1.2.md §5b.3); the extractor and
the analyzer share ``_plain_imports``/``_from_imports`` so they never drift.
"""

from tree_sitter import Node, Tree

from zhao.packs import ExtractedImport


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _plain_imports(node: Node) -> list[ExtractedImport]:
    """`import a, b as c` -> one ExtractedImport per bound module (names [])."""
    out: list[ExtractedImport] = []
    for ch in node.children:
        if ch.type == "dotted_name":
            out.append(ExtractedImport(_text(ch), [], [], None))
        elif ch.type == "aliased_import":
            nm = ch.child_by_field_name("name")
            al = ch.child_by_field_name("alias")
            if nm is not None:
                out.append(
                    ExtractedImport(_text(nm), [], [], _text(al) if al is not None else None)
                )
    return out


def _from_imports(node: Node) -> list[ExtractedImport]:
    """`from m import a, b as c, *` -> bound names + parallel source_names."""
    mod = node.child_by_field_name("module_name")
    names: list[str] = []
    source_names: list[str] = []
    for ch in node.children:
        if mod is not None and ch.id == mod.id:
            continue
        if ch.type == "dotted_name":
            names.append(_text(ch))
            source_names.append(_text(ch))
        elif ch.type == "aliased_import":
            nm = ch.child_by_field_name("name")
            al = ch.child_by_field_name("alias")
            if nm is not None:
                # names = BOUND local name; source_names = ORIGINAL
                names.append(_text(al) if al is not None else _text(nm))
                source_names.append(_text(nm))
        elif ch.type == "wildcard_import":
            names.append("*")
            source_names.append("*")
    return [ExtractedImport(_text(mod) if mod is not None else "", names, source_names, None)]


def analyze_imports(tree: Tree) -> list[tuple[int, int, ExtractedImport]]:
    """Import sites (start_byte, end_byte, ExtractedImport) in source order.

    Parallel to extract()'s imports list; the byte ranges let the resolver
    scope-limit rule-1/rule-2 conflict checks to imports VISIBLE in the ref's
    scope chain (m1.2.md §5b.3) rather than file-wide.
    """
    out: list[tuple[int, int, ExtractedImport]] = []

    def visit(node: Node) -> None:
        if node.type == "import_statement":
            for imp in _plain_imports(node):
                out.append((node.start_byte, node.end_byte, imp))
            return
        if node.type == "import_from_statement":
            for imp in _from_imports(node):
                out.append((node.start_byte, node.end_byte, imp))
            return
        for ch in node.children:
            visit(ch)

    visit(tree.root_node)
    return out
