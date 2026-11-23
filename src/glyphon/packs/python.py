"""Python language pack (m1.md §3.2): symbols, refs, imports + binding analysis.

Extraction is tolerant: tree-sitter recovers from bad syntax with ERROR
regions, and every field access below is guarded, so extract() never raises
on malformed input. ERROR regions themselves are surfaced by read.diagnostics
via live reparse, not here.

``analyze_bindings`` supports conservative resolution rule 0 (m1.md §3.5):
it records module-level def/class vs other bindings and per-function-scope
bound names (parameters, assignment/for/with-as/except-as/walrus targets,
nested def/class names). Import names are deliberately NOT bindings.
"""

from collections import Counter
from dataclasses import dataclass

import tree_sitter_python
from tree_sitter import Language, Node, Parser, Tree

from glyphon.packs import (
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
    remember_source,
)

_PARSER = Parser(Language(tree_sitter_python.language()))

_DEF_TYPES = ("function_definition", "class_definition")
_PATTERN_TYPES = ("tuple_pattern", "list_pattern", "pattern_list", "as_pattern_target")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


class PythonPack:
    language_id = "python"
    extensions = (".py",)

    def parse(self, source: bytes) -> Tree:
        remember_source(source)
        return _PARSER.parse(source)

    def extract(self, tree: Tree, source: bytes) -> Extraction:
        symbols: list[ExtractedSymbol] = []
        refs: list[ExtractedRef] = []
        imports: list[ExtractedImport] = []

        # scopes: tuple of (name, kind) for enclosing class/function scopes;
        # stack: tuple of (name_path, start_byte, end_byte) for in_symbol.
        def visit(node: Node, scopes: tuple, stack: tuple) -> None:
            ntype = node.type
            inner = None
            if ntype == "decorated_definition":
                cand = node.child_by_field_name("definition")
                if cand is not None and cand.type in _DEF_TYPES:
                    inner = cand
            elif ntype in _DEF_TYPES:
                inner = node
            if inner is not None:
                name_node = inner.child_by_field_name("name")
                body = inner.child_by_field_name("body")
                if name_node is not None and body is not None:
                    name = _text(name_node)
                    name_path = "/".join([n for n, _k in scopes] + [name])
                    if inner.type == "class_definition":
                        kind = "class"
                    elif scopes and scopes[-1][1] == "class":
                        kind = "method"
                    else:
                        kind = "function"
                    symbols.append(
                        ExtractedSymbol(
                            name_path=name_path,
                            kind=kind,
                            start_byte=node.start_byte,  # incl. decorators
                            end_byte=node.end_byte,
                            body_start=body.start_byte,
                            body_end=body.end_byte,
                        )
                    )
                    new_scopes = scopes + ((name, "class" if kind == "class" else "function"),)
                    new_stack = stack + ((name_path, node.start_byte, node.end_byte),)
                    for ch in node.children:
                        if ch.id == inner.id:
                            for c2 in inner.children:
                                visit(c2, new_scopes, new_stack)
                        else:
                            visit(ch, new_scopes, new_stack)
                    return
                # incomplete definition (syntax error): keep walking for refs
            if ntype == "call":
                fn = node.child_by_field_name("function")
                if fn is not None and fn.type in ("identifier", "attribute"):
                    refs.append(
                        ExtractedRef(
                            target_name=_text(fn),
                            kind="call" if fn.type == "identifier" else "attribute_call",
                            start_byte=node.start_byte,
                            end_byte=node.end_byte,
                            in_symbol=stack[-1][0] if stack else None,
                        )
                    )
                for ch in node.children:
                    visit(ch, scopes, stack)
                return
            if ntype == "import_statement":
                for ch in node.children:
                    if ch.type == "dotted_name":
                        imports.append(ExtractedImport(_text(ch), [], None))
                    elif ch.type == "aliased_import":
                        nm = ch.child_by_field_name("name")
                        al = ch.child_by_field_name("alias")
                        if nm is not None:
                            imports.append(
                                ExtractedImport(
                                    _text(nm), [], _text(al) if al is not None else None
                                )
                            )
                return
            if ntype == "import_from_statement":
                mod = node.child_by_field_name("module_name")
                names: list[str] = []
                for ch in node.children:
                    if mod is not None and ch.id == mod.id:
                        continue
                    if ch.type == "dotted_name":
                        names.append(_text(ch))
                    elif ch.type == "aliased_import":
                        nm = ch.child_by_field_name("name")
                        if nm is not None:
                            names.append(_text(nm))
                    elif ch.type == "wildcard_import":
                        names.append("*")
                imports.append(
                    ExtractedImport(_text(mod) if mod is not None else "", names, None)
                )
                return
            for ch in node.children:
                visit(ch, scopes, stack)

        visit(tree.root_node, (), ())
        return symbols, refs, imports


# --- rule-0 binding analysis (m1.md §3.5) ----------------------------------


@dataclass(frozen=True)
class FunctionScope:
    start_byte: int
    end_byte: int
    names: frozenset[str]


@dataclass(frozen=True)
class Bindings:
    module_defs: dict[str, int]  # module-level def/class counts per name
    module_other: dict[str, int]  # other module-level bindings per name
    functions: tuple[FunctionScope, ...]


_CLASS_SCOPE = object()  # class-body bindings are neither module nor function


def analyze_bindings(tree: Tree) -> Bindings:
    module_defs: Counter = Counter()
    module_other: Counter = Counter()
    functions: list[tuple[int, int, set[str]]] = []  # frozen after the walk

    def bind(name: str, scope) -> None:
        if scope is None:
            module_other[name] += 1
        elif scope is not _CLASS_SCOPE:
            scope.add(name)

    def define(name: str, scope) -> None:
        if scope is None:
            module_defs[name] += 1
        elif scope is not _CLASS_SCOPE:
            scope.add(name)

    def target_names(node: Node | None):
        if node is None:
            return
        if node.type == "identifier":
            yield _text(node)
        elif node.type in _PATTERN_TYPES:
            for ch in node.children:
                yield from target_names(ch)
        # attribute/subscript targets bind no local name

    def param_names(params: Node | None) -> set[str]:
        out: set[str] = set()
        if params is None:
            return out

        def rec(n: Node) -> None:
            if n.type == "identifier":
                out.add(_text(n))
                return
            if n.type.endswith("parameter"):
                nm = n.child_by_field_name("name")
                if nm is not None:
                    out.update(target_names(nm))
                    return  # skip default value / type annotation expressions
            for i, ch in enumerate(n.children):
                if n.field_name_for_child(i) in ("value", "type"):
                    continue
                rec(ch)

        for ch in params.children:
            rec(ch)
        return out

    def visit(node: Node, scope) -> None:
        ntype = node.type
        if ntype == "decorated_definition":
            inner = node.child_by_field_name("definition")
            for ch in node.children:
                if inner is None or ch.id != inner.id:
                    visit(ch, scope)  # decorators evaluate in the enclosing scope
            if inner is not None:
                visit(inner, scope)
            return
        if ntype in _DEF_TYPES:
            nm = node.child_by_field_name("name")
            if nm is not None:
                define(_text(nm), scope)
            if ntype == "function_definition":
                names = param_names(node.child_by_field_name("parameters"))
                functions.append((node.start_byte, node.end_byte, names))
                for ch in node.children:
                    visit(ch, names)
            else:
                for ch in node.children:
                    visit(ch, _CLASS_SCOPE)
            return
        if ntype == "lambda":
            names = param_names(node.child_by_field_name("parameters"))
            functions.append((node.start_byte, node.end_byte, names))
            for ch in node.children:
                visit(ch, names)
            return
        if ntype in ("assignment", "augmented_assignment", "for_statement"):
            for name in target_names(node.child_by_field_name("left")):
                bind(name, scope)
        elif ntype == "named_expression":
            nm = node.child_by_field_name("name")
            if nm is not None:
                for name in target_names(nm):
                    bind(name, scope)
        elif ntype in ("with_item", "except_clause"):
            for ch in node.children:
                if ch.type == "as_pattern":
                    al = ch.child_by_field_name("alias")
                    if al is not None:
                        for name in target_names(al):
                            bind(name, scope)
        elif ntype in ("import_statement", "import_from_statement"):
            return  # imports are step-2 material, not rule-0 bindings
        for ch in node.children:
            visit(ch, scope)

    visit(tree.root_node, None)
    return Bindings(
        dict(module_defs),
        dict(module_other),
        tuple(FunctionScope(s, e, frozenset(n)) for s, e, n in functions),
    )