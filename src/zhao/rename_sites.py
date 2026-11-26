"""Internal AST helpers for graph-checked rename (M3.3, m3.md §3.3).

Pure reads: the site set comes from the GRAPH (resolved USES edges) plus the
pack's own parse tree for IDENTIFIER byte ranges — never from text search.
This module stays under the repository's 500-line rule by holding only the
range-extraction primitives; ``zhao.rename`` owns the policy/transaction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from zhao.packs import pack_for_path, parse_source

_PY_DEF = ("function_definition", "class_definition", "decorated_definition")
_TS_DEF = (
    "function_declaration", "class_declaration", "method_definition",
    "interface_declaration", "type_alias_declaration", "export_statement",
    "lexical_declaration", "variable_declaration",
)
_DEF_TYPES = _PY_DEF + _TS_DEF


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

    if pack.language_id == "elixir":
        from zhao.packs.elixir_resolve import definition_name_range

        rng = definition_name_range(tree.root_node, target)
        if rng is not None:
            return rng
        return target, target + len(old_name.encode("utf-8"))

    def find(node):
        if node.start_byte == target and node.type in _DEF_TYPES:
            return node
        for ch in node.children:
            got = find(ch)
            if got is not None:
                return got
        return None

    node = find(tree.root_node)
    if node is not None:
        if node.type in ("decorated_definition", "export_statement"):
            inner = node.child_by_field_name("definition")
            if inner is None:
                inner = node.child_by_field_name("declaration")
            if inner is None:
                for ch in node.children:
                    if ch.type in _DEF_TYPES and ch.type not in (
                        "decorated_definition", "export_statement"
                    ):
                        inner = ch
                        break
            node = inner
        if node is not None:
            name = node.child_by_field_name("name")
            if name is None and node.type in ("lexical_declaration", "variable_declaration"):
                for ch in node.children:
                    if ch.type == "variable_declarator":
                        name = ch.child_by_field_name("name")
                        break
            if name is not None:
                return name.start_byte, name.end_byte
    return target, target + len(old_name.encode("utf-8"))


def import_bindings(file: str, source: bytes, symbols: list[dict]) -> list[ImportBinding]:
    """All from-import source-name identifiers of one file, with metadata.

    Python ``from m import a as b`` yields the range of ``a`` with bound name
    ``b``; TypeScript named/default imports are handled the same way. The
    module-level flag lets the caller distinguish re-export bindings and
    module-scope collisions from function-local imports.
    """
    pack = pack_for_path(file)
    tree = parse_source(pack, file, source)
    is_py = pack.language_id == "python"
    out: list[ImportBinding] = []

    def emit(name_node, bound: str, module: str, stmt) -> None:
        if name_node is None or not bound:
            return
        out.append(
            ImportBinding(
                file, name_node.start_byte, name_node.end_byte, bound,
                _text(name_node), module, enclosing_symbol(stmt.start_byte, symbols) is None,
            )
        )

    def visit(node) -> None:
        if is_py and node.type == "import_from_statement":
            mod_node = node.child_by_field_name("module_name")
            module = _text(mod_node) if mod_node is not None else ""
            for ch in node.children:
                if mod_node is not None and ch.id == mod_node.id:
                    continue
                if ch.type == "aliased_import":
                    src_node = ch.child_by_field_name("name")
                    alias = ch.child_by_field_name("alias")
                    bound = _text(alias) if alias is not None else (
                        _text(src_node) if src_node is not None else ""
                    )
                    emit(src_node, bound, module, node)
                elif ch.type == "dotted_name":
                    emit(ch, _text(ch), module, node)
            return
        if not is_py and node.type == "import_statement":
            src = node.child_by_field_name("source")
            module = ""
            if src is not None:
                for ch in src.children:
                    if ch.type == "string_fragment":
                        module = _text(ch)
                        break
                if not module:
                    module = _text(src).strip("\"'")
            clause = next((c for c in node.children if c.type == "import_clause"), None)
            if clause is not None:
                for c2 in clause.children:
                    if c2.type == "identifier":  # default import
                        emit(c2, _text(c2), module, node)
                    elif c2.type == "named_imports":
                        for spec in c2.children:
                            if spec.type != "import_specifier":
                                continue
                            nm = spec.child_by_field_name("name")
                            al = spec.child_by_field_name("alias")
                            if nm is not None:
                                emit(nm, _text(al) if al is not None else _text(nm), module, node)
            return
        for ch in node.children:
            visit(ch)

    visit(tree.root_node)
    return out


def module_bound_names(file: str, source: bytes, imports: list[ImportBinding]) -> set[str]:
    """Module-scope bindings (def/assignment/import) of one file.

    ``analyze_bindings`` deliberately excludes module-level imports from its
    binding maps (they are resolution step-2 material), so the import bound
    names are unioned back in here for the M3.3 collision rule.
    """
    pack = pack_for_path(file)
    tree = parse_source(pack, file, source)
    if pack.language_id == "python":
        from zhao.packs.python import analyze_bindings
        b = analyze_bindings(tree)
    elif pack.language_id == "elixir":
        # Elixir exposes its binding analysis through the pack's analyze()
        # capability (the single shared walk), not a module analyze_bindings.
        b = pack.analyze(tree).bindings
    else:
        from zhao.packs.typescript import analyze_bindings
        b = analyze_bindings(tree)
    names = set(b.module_defs) | set(b.module_other)
    names.update(imp.bound_name for imp in imports if imp.module_level)
    return names
