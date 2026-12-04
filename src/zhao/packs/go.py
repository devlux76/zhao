"""Go language pack (third-language validation of the pack contract, §3).

Grammar names probed against tree-sitter-go 0.25.0 (not guessed):
``function_declaration`` / ``method_declaration`` (name/parameters/body fields,
method receiver is a parameter_list whose type ends in a type_identifier);
``call_expression`` (function field = identifier or selector_expression with
operand/field); ``import_declaration`` -> ``import_spec`` (name/path fields;
path content node ends in ``_string_literal_content``); binding nodes
``parameter_declaration``, ``short_var_declaration``, ``var_spec`` /
``const_spec``, ``type_spec`` and ``range_clause``.

Conventions:
- Functions are symbols with name_path = the function name. Methods use
  ``ReceiverType/Method`` (Go has no classes; the receiver type is the
  enclosing scope), e.g. ``Counter/Inc``.
- A bare identifier call is a same-package ``call`` ref. A selector call whose
  operand is an IMPORT qualifier is also a ``call`` ref, with the dot-free
  stored name ``qualifier__Func`` (the shared core refuses dotted names). Its
  import binding is translated into a virtual import site by ``analyze_imports``
  so the core's rule 2 maps the module path and calls the pack's target_ids.
  All other selector calls (method/field values) are ``attribute_call`` refs,
  which the core deliberately leaves unresolved (no receiver-type analysis).
- Go imports bind the package name = last path segment, or the explicit alias;
  blank/dot imports bind no usable qualifier. Effective qualifiers are stored
  in ExtractedImport.alias; names/source_names stay empty for real imports.
- No re-export hop exists in Go: Analysis.exports is None.

Extraction and analysis are tolerant: guarded field access, no raise on bad
syntax. Registration happens in zhao.packs (registry bootstrap below).
"""

from collections import Counter
from dataclasses import dataclass

import tree_sitter_go
from tree_sitter import Language, Node, Parser, Tree

from zhao.packs import (
    Analysis,
    ExtractedImport,
    ExtractedRef,
    ExtractedSymbol,
    Extraction,
    canonical_target,
    remember_source,
)
from zhao.packs.checks import GO_CHECK, CheckSpec
from zhao.packs.go_resolve import (
    module_candidates as _go_module_candidates,
    package_name,
    qualified_target,
    target_ids as _go_target_ids,
)
from zhao.packs.rename import definition_at, name_range, reference_name

_PARSER = Parser(Language(tree_sitter_go.language()))
_DECLS = ("function_declaration", "method_declaration")
_BIND_DECLS = ("short_var_declaration", "var_declaration", "const_declaration")
_PARAM_DECLS = ("parameter_declaration", "variadic_parameter_declaration")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def _receiver_type(receiver: Node | None) -> str | None:
    """Receiver type name from a method's receiver parameter_list."""
    if receiver is None:
        return None

    def rec(n: Node):
        if n.type == "type_identifier":
            return _text(n)
        for ch in n.children:
            found = rec(ch)
            if found is not None:
                return found
        return None

    return rec(receiver)


class GoPack:
    language_id = "go"
    extensions = (".go",)

    def check_spec(self) -> CheckSpec:
        return GO_CHECK

    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None:
        # Preserve the existing rename range coverage for Go functions, and
        # anchor type declarations at their type_spec's name.
        return name_range(
            definition_at(tree.root_node, byte, ("function_declaration",))
        ) or name_range(definition_at(tree.root_node, byte, ("type_spec",)))

    def rename_import_sites(self, tree: Tree) -> tuple[()]:
        # Package imports have no source identifier naming the imported symbol.
        return ()

    def reference_name_node(self, node: Node) -> Node | None:
        return reference_name(
            node,
            {"call_expression": ("function",)},
            {"selector_expression": "field"},
            ("identifier", "field_identifier", "type_identifier"),
        )

    def parse(self, source: bytes) -> Tree:
        remember_source(source)
        return _PARSER.parse(source)

    def extract(self, tree: Tree, source: bytes) -> Extraction:
        symbols: list[ExtractedSymbol] = []
        refs: list[ExtractedRef] = []
        # Import qualifiers are known before the walk; a selector call can then
        # be classified as a resolvable package call vs. an opaque method call.
        aliases = {imp.alias for _, _, imp in _real_import_sites(tree) if imp.alias}
        stack: tuple = ()

        def visit(node: Node) -> None:
            nonlocal stack
            ntype = node.type
            if ntype in _DECLS:
                name_node = node.child_by_field_name("name")
                body = node.child_by_field_name("body")
                if name_node is not None and body is not None:
                    name = _text(name_node)
                    if ntype == "method_declaration":
                        recv = _receiver_type(node.child_by_field_name("receiver"))
                        name_path = f"{recv}/{name}" if recv else name
                        kind = "method"
                    else:
                        name_path, kind = name, "function"
                    symbols.append(
                        ExtractedSymbol(
                            name_path=name_path,
                            kind=kind,
                            start_byte=node.start_byte,
                            end_byte=node.end_byte,
                            body_start=body.start_byte,
                            body_end=body.end_byte,
                        )
                    )
                    old = stack
                    stack = stack + ((name_path, node.start_byte, node.end_byte),)
                    for ch in node.children:
                        visit(ch)
                    stack = old
                    return
                for ch in node.children:
                    visit(ch)
                return
            if ntype == "type_declaration":
                for ch in node.children:
                    if ch.type != "type_spec":
                        continue
                    name_node = ch.child_by_field_name("name")
                    type_node = ch.child_by_field_name("type")
                    if name_node is None or type_node is None:
                        continue
                    name = _text(name_node)
                    kind = {"struct_type": "struct", "interface_type": "interface"}.get(
                        type_node.type, "type"
                    )
                    symbols.append(
                        ExtractedSymbol(
                            name_path=name,
                            kind=kind,
                            start_byte=ch.start_byte,
                            end_byte=ch.end_byte,
                            body_start=type_node.start_byte,
                            body_end=type_node.end_byte,
                        )
                    )
                    # Field/receiver types inside the spec are uses BY the type:
                    # keep the type symbol on the stack so impact names it.
                    old = stack
                    stack = stack + ((name, ch.start_byte, ch.end_byte),)
                    for sub in ch.children:
                        visit(sub)
                    stack = old
                return
            if ntype == "type_identifier":
                parent = node.parent
                is_def_name = (
                    parent is not None
                    and parent.type == "type_spec"
                    and parent.child_by_field_name("name") == node
                )
                # A type used through a package qualifier (other.Widget) has no
                # per-use import site in analyze_imports; emitting the bare name
                # could hit a same-named local type, so leave it unresolved.
                in_qualified_type = parent is not None and parent.type == "qualified_type"
                if not is_def_name and not in_qualified_type:
                    refs.append(
                        ExtractedRef(
                            _text(node), "call",
                            node.start_byte, node.end_byte,
                            stack[-1][0] if stack else None,
                        )
                    )
                for ch in node.children:
                    visit(ch)
                return
            if ntype == "call_expression":
                fn = node.child_by_field_name("function")
                enc = stack[-1][0] if stack else None
                if fn is not None:
                    if fn.type == "identifier":
                        refs.append(
                            ExtractedRef(
                                _text(fn), "call", node.start_byte, node.end_byte, enc
                            )
                        )
                    elif fn.type == "selector_expression":
                        operand = fn.child_by_field_name("operand")
                        field = fn.child_by_field_name("field")
                        if operand is not None and field is not None:
                            if operand.type == "identifier" and _text(operand) in aliases:
                                refs.append(
                                    ExtractedRef(
                                        qualified_target(_text(operand), _text(field)),
                                        "call", node.start_byte, node.end_byte, enc,
                                    )
                                )
                            else:
                                refs.append(
                                    ExtractedRef(
                                        _text(field), "attribute_call",
                                        node.start_byte, node.end_byte, enc,
                                    )
                                )
                        else:
                            refs.append(
                                ExtractedRef(
                                    canonical_target(_text(fn)), "attribute_call",
                                    node.start_byte, node.end_byte, enc,
                                )
                            )
                for ch in node.children:
                    visit(ch)
                return
            if ntype == "import_declaration":
                return  # imports are reported by analyze_imports, not refs
            for ch in node.children:
                visit(ch)

        visit(tree.root_node)
        return symbols, refs, _imports_of(tree)

    # --- resolution capabilities (language-abstraction.md §2) --------------

    def analyze(self, tree: Tree) -> Analysis:
        bindings = analyze_bindings(tree)
        # Go has no re-export visibility: exports is None (like Python).
        return Analysis(bindings, analyze_imports(tree, bindings), None)

    def module_candidates(self, file: str, module: str) -> list[str]:
        return _go_module_candidates(file, module)

    def map_module(self, file: str, module: str, exists) -> str | None:
        # The selection algorithm stays language-neutral in core (exactly-one
        # present); this is the polymorphic dispatch seam.
        from zhao.resolve_modules import _exactly_one

        return _exactly_one(self.module_candidates(file, module), exists)

    def target_ids(self, file: str, name: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
        return _go_target_ids(file, name, plain_ids, analysis_for, hop_mapper)


# --- import declarations + qualified-call binding sites --------------------


def _specs(node: Node) -> list[Node]:
    """import_spec nodes of a declaration (grouped in import_spec_list or bare)."""
    if node.type == "import_spec":
        return [node]
    out: list[Node] = []

    def rec(n: Node) -> None:
        for ch in n.children:
            if ch.type == "import_spec":
                out.append(ch)
            elif ch.type == "interpreted_string_literal" or ch.type == "raw_string_literal":
                continue
            else:
                rec(ch)

    rec(node)
    return out


def _import_path(spec: Node) -> str:
    path = spec.child_by_field_name("path")
    if path is None:
        return ""
    for ch in path.children:
        if ch.type.endswith("_string_literal_content"):
            return _text(ch)
    return _text(path).strip('"`')


def _imports_from_decl(node: Node) -> list[ExtractedImport]:
    out: list[ExtractedImport] = []
    for spec in _specs(node):
        path = _import_path(spec)
        if not path:
            continue
        name_node = spec.child_by_field_name("name")
        explicit = _text(name_node) if name_node is not None else None
        if explicit is None:
            bound = package_name(path)  # implicit: last path segment
        elif explicit in ("_", "."):
            bound = None  # blank/dot imports bind no qualifier
        else:
            bound = explicit
        out.append(ExtractedImport(path, [], [], bound))
    return out


def _imports_of(tree: Tree) -> list[ExtractedImport]:
    out: list[ExtractedImport] = []
    for imp in _real_import_sites(tree):
        out.append(imp[2])
    return out


def _real_import_sites(tree: Tree) -> list[tuple[int, int, ExtractedImport]]:
    """Real Go import declarations as (start_byte, end_byte, ExtractedImport)."""
    out: list[tuple[int, int, ExtractedImport]] = []

    def visit(node: Node) -> None:
        if node.type == "import_declaration":
            for imp in _imports_from_decl(node):
                out.append((node.start_byte, node.end_byte, imp))
            return
        for ch in node.children:
            visit(ch)

    visit(tree.root_node)
    return out


def _calls(tree: Tree):
    def visit(node: Node):
        if node.type == "call_expression":
            yield node
        for ch in node.children:
            yield from visit(ch)

    yield from visit(tree.root_node)


def _shadowed(bindings, qualifier: str, at: int) -> bool:
    """A local parameter/variable named like the import wins (no virtual hop)."""
    return any(
        sc.start_byte <= at < sc.end_byte and qualifier in sc.names
        for sc in bindings.functions
    )


def analyze_imports(tree: Tree, bindings=None) -> list[tuple[int, int, ExtractedImport]]:
    """Real imports plus per-call virtual sites for resolved qualifiers.

    A virtual site carries the encoded qualified call name in ``names`` and the
    plain Go function name in ``source_names``, so the core's rule 2 maps the
    import path and hands the function name to the pack's target_ids. It is
    scoped to the exact call's byte range: sibling calls cannot see it. Local
    shadowing and duplicate qualifiers are refused (zero-FP).
    """
    real = _real_import_sites(tree)
    by_alias: dict[str, str] = {}
    ambiguous: set[str] = set()
    for _, _, imp in real:
        if imp.alias is None:
            continue
        if imp.alias in by_alias and by_alias[imp.alias] != imp.module:
            ambiguous.add(imp.alias)
        by_alias[imp.alias] = imp.module
    virtual: list[tuple[int, int, ExtractedImport]] = []
    for call in _calls(tree):
        fn = call.child_by_field_name("function")
        if fn is None or fn.type != "selector_expression":
            continue
        operand = fn.child_by_field_name("operand")
        field = fn.child_by_field_name("field")
        if operand is None or field is None or operand.type != "identifier":
            continue
        qual, func = _text(operand), _text(field)
        module = by_alias.get(qual)
        if module is None or qual in ambiguous:
            continue
        if bindings is not None and _shadowed(bindings, qual, call.start_byte):
            continue
        virtual.append(
            (
                call.start_byte,
                call.end_byte,
                ExtractedImport(
                    module, [qualified_target(qual, func)], [func], qual
                ),
            )
        )
    return sorted(real + virtual, key=lambda site: site[0])


# --- rule-0 binding analysis (m1.md §3.5) ----------------------------------


@dataclass(frozen=True)
class FunctionScope:
    start_byte: int
    end_byte: int
    names: frozenset[str]
    has_star: bool = False  # Go has no wildcard imports; shape parity only


@dataclass(frozen=True)
class Bindings:
    module_defs: dict[str, int]  # top-level func/type declarations
    module_other: dict[str, int]  # top-level var/const declarations
    functions: tuple[FunctionScope, ...]
    classes: tuple = ()  # Go has no class-body shadowing


class _Scope:
    __slots__ = ("names",)

    def __init__(self, names: set[str] | None = None):
        self.names = names if names is not None else set()


def _identifiers(node: Node | None):
    if node is None:
        return
    if node.type in ("identifier", "field_identifier"):
        yield _text(node)
        return
    if node.type in (
        "expression_list", "parameter_list", "parenthesized_expression",
        "assignment_pattern",
    ):
        for ch in node.children:
            yield from _identifiers(ch)


def _param_names(params: Node | None) -> set[str]:
    out: set[str] = set()
    if params is None:
        return out

    def rec(n: Node) -> None:
        if n.type in _PARAM_DECLS:
            nm = n.child_by_field_name("name")
            if nm is not None:
                out.add(_text(nm))
            return  # skip type/default expressions
        for ch in n.children:
            rec(ch)

    rec(params)
    return out


def _decl_targets(node: Node):
    """Name nodes bound by a short var / var / const declaration."""
    if node.type == "short_var_declaration":
        yield node.child_by_field_name("left")
        return
    for ch in node.children:
        if ch.type in ("var_spec", "const_spec"):
            yield ch.child_by_field_name("name")


def analyze_bindings(tree: Tree) -> Bindings:
    module_defs: Counter = Counter()
    module_other: Counter = Counter()
    functions: list[tuple[int, int, _Scope]] = []

    def bind(name: str, scope) -> None:
        if scope is None:
            module_other[name] += 1
        else:
            scope.names.add(name)

    def define(name: str, scope) -> None:
        if scope is None:
            module_defs[name] += 1
        else:
            scope.names.add(name)

    def visit(node: Node, scope) -> None:
        ntype = node.type
        if ntype in _DECLS:
            if ntype == "function_declaration":
                nm = node.child_by_field_name("name")
                if nm is not None:
                    define(_text(nm), scope)
            inner = _Scope(_param_names(node.child_by_field_name("parameters")))
            functions.append((node.start_byte, node.end_byte, inner))
            for ch in node.children:
                visit(ch, inner)
            return
        if ntype == "func_literal":
            inner = _Scope(_param_names(node.child_by_field_name("parameters")))
            functions.append((node.start_byte, node.end_byte, inner))
            for ch in node.children:
                visit(ch, inner)
            return
        if ntype in _BIND_DECLS:
            for target in _decl_targets(node):
                for name in _identifiers(target):
                    bind(name, scope)
            for ch in node.children:
                visit(ch, scope)
            return
        if ntype == "type_declaration":
            for ch in node.children:
                if ch.type == "type_spec":
                    nm = ch.child_by_field_name("name")
                    if nm is not None:
                        define(_text(nm), scope)
            return
        if ntype == "range_clause":
            for name in _identifiers(node.child_by_field_name("left")):
                bind(name, scope)
            for ch in node.children:
                visit(ch, scope)
            return
        if ntype == "import_declaration":
            # Module-level imports are step-2 material, NOT rule-0 bindings.
            return
        for ch in node.children:
            visit(ch, scope)

    visit(tree.root_node, None)
    return Bindings(
        dict(module_defs),
        dict(module_other),
        tuple(FunctionScope(s, e, frozenset(sc.names)) for s, e, sc in functions),
        (),
    )
