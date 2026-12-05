"""TypeScript language pack (m1.2.md §3): symbols, refs, imports + bindings.

Registered for ``.ts`` and ``.tsx``. The installed tree-sitter-typescript
0.23.2 exposes ``language_typescript()`` and ``language_tsx()`` (NOT
``language()``/``tsx()``). ``parse_path`` dispatches ``.tsx`` to the tsx
grammar (the plain TS grammar ERRORs on JSX); ``parse`` uses the TS grammar.
Both parse paths remember_source() for the content-addressed source cache.

Extraction is tolerant: every field access is guarded so extract() never
raises on malformed input (ERROR regions are surfaced by read.diagnostics).

``analyze_bindings`` supports conservative resolution rule 0 (m1.2.md §3,
m1.md §3.5): parameters, const/let/var declarator names, function/class
declarations, for-loop bindings and catch parameters. Module-level imports
are step-2 material, NOT rule-0 bindings. ``analyze_imports`` returns import
sites with byte ranges so the resolver can scope-limit conflict checks.
"""

from collections import Counter
from dataclasses import dataclass

import tree_sitter_typescript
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
from zhao.packs.checks import TYPESCRIPT_CHECK, CheckSpec
from zhao.packs.rename import (
    reference_name,
    typescript_definition_name_range,
    typescript_module_string as _module_string,
    typescript_rename_import_sites,
)

_TS_PARSER = Parser(Language(tree_sitter_typescript.language_typescript()))
_TSX_PARSER = Parser(Language(tree_sitter_typescript.language_tsx()))

import re
import textwrap

_DECL_TYPES = (
    "function_declaration",
    "generator_function_declaration",  # fb814aa: standard TS/JS recall gap
    "class_declaration",
    "interface_declaration",
    "type_alias_declaration",
    "method_definition",
    "enum_declaration",  # fb814aa: value declaration, visible as a symbol
    "internal_module",  # fb814aa: `namespace X {}` (grammar: internal_module)
)
_LEX_DECLS = ("lexical_declaration", "variable_declaration")
_FUNC_VALUES = ("arrow_function", "function_expression")
_BRACE_KINDS = frozenset({"function", "method"})
_DEF_HEAD_TS = re.compile(
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:function|class|interface|enum|namespace|type|const|let|var)\s+([A-Za-z_$][\w$]*)"
)
_PATTERN_TYPES = (
    "object_pattern",
    "array_pattern",
    "rest_pattern",
    "assignment_pattern",
    "pair_pattern",
)


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


class TypeScriptPack:
    language_id = "typescript"
    extensions = (".ts", ".tsx")
    # 71cadd9: this grammar depends on the file suffix, so the analysis cache
    # key must include it and the core's one-time legacy repair re-resolves
    # stored refs for files that opt in here.
    legacy_analysis_suffix_repair = True
    rename_import_sites = staticmethod(typescript_rename_import_sites)

    def check_spec(self) -> CheckSpec:
        return TYPESCRIPT_CHECK

    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None:
        return typescript_definition_name_range(tree, byte, _LEX_DECLS)

    def reference_name_node(self, node: Node) -> Node | None:
        return reference_name(
            node,
            {"call_expression": ("function",), "new_expression": ("constructor",)},
            {"member_expression": "property"},
            ("identifier", "property_identifier"),
        )

    def parse(self, source: bytes) -> Tree:
        remember_source(source)
        return _TS_PARSER.parse(source)

    def parse_path(self, path: str, source: bytes) -> Tree:
        remember_source(source)
        parser = _TSX_PARSER if str(path).lower().endswith(".tsx") else _TS_PARSER
        return parser.parse(source)

    def full_definition_name(self, path: str, code: str) -> str | None:
        """The defined name when ``code`` is ONE whole TS definition, else None.

        Optional pack capability (issue #213): only TypeScript implements it,
        so the Python splice path is untouched. A bare statement list such as
        ``return a + b`` stays a body; a broken definition still resolves to
        definition mode so it refuses syntax_rejected instead of nesting.
        """
        text = textwrap.dedent(code.replace("\r\n", "\n").replace("\r", "\n"))
        if not text.strip():
            return None
        tree = self.parse_path(path, text.encode("utf-8"))
        stmts = [n for n in tree.root_node.children if n.type != "comment"]
        if len(stmts) != 1:
            if tree.root_node.has_error:
                for line in text.split("\n"):
                    stripped = line.strip()
                    if not stripped or stripped.startswith("//"):
                        continue
                    m = _DEF_HEAD_TS.match(stripped)
                    return m.group(1) if m else None
            return None
        node = stmts[0]
        if node.type == "export_statement":
            node = node.child_by_field_name("declaration")
        if node is None:
            return None
        if node.type in _DECL_TYPES:
            name_node, _body, _kind = _symbol_parts(node)
            return _text(name_node) if name_node is not None else None
        if node.type in _LEX_DECLS:
            decls = [c for c in node.children if c.type == "variable_declarator"]
            if len(decls) != 1:
                return None
            decl = decls[0]
            value = decl.child_by_field_name("value")
            if value is None or value.type not in _FUNC_VALUES:
                return None
            name_node = decl.child_by_field_name("name")
            return _text(name_node) if name_node is not None else None
        return None

    def extract(self, tree: Tree, source: bytes) -> Extraction:
        symbols: list[ExtractedSymbol] = []
        refs: list[ExtractedRef] = []
        imports: list[ExtractedImport] = []

        # scopes: tuple of (name, kind) for enclosing class/function scopes;
        # stack: tuple of (name_path, start_byte, end_byte) for in_symbol.
        def emit_decl(node: Node, scopes: tuple, stack: tuple, outer: Node) -> None:
            name_node, body, kind = _symbol_parts(node)
            if name_node is None or body is None:
                # incomplete definition (syntax error): keep walking for refs
                for ch in node.children:
                    visit(ch, scopes, stack)
                return
            name = _text(name_node)
            name_path = "/".join([n for n, _k in scopes] + [name])
            symbols.append(
                ExtractedSymbol(
                    name_path=name_path,
                    kind=kind,
                    start_byte=outer.start_byte,  # incl. export wrapper
                    end_byte=outer.end_byte,
                    body_start=body.start_byte,
                    body_end=body.end_byte,
                )
            )
            scope_kind = "class" if kind == "class" else "function"
            new_scopes = scopes + ((name, scope_kind),)
            new_stack = stack + ((name_path, outer.start_byte, outer.end_byte),)
            for ch in node.children:
                visit(ch, new_scopes, new_stack)

        def declarator_symbol(decl: Node, scopes: tuple, stack: tuple, outer: Node) -> None:
            name_node = decl.child_by_field_name("name")
            value = decl.child_by_field_name("value")
            if (
                name_node is not None
                and value is not None
                and value.type in _FUNC_VALUES
            ):
                body = value.child_by_field_name("body")
                if body is not None:
                    name = _text(name_node)
                    name_path = "/".join([n for n, _k in scopes] + [name])
                    symbols.append(
                        ExtractedSymbol(
                            name_path=name_path,
                            kind="function",
                            start_byte=outer.start_byte,
                            end_byte=outer.end_byte,
                            body_start=body.start_byte,  # expr body = the expression
                            body_end=body.end_byte,
                        )
                    )
                    new_scopes = scopes + ((name, "function"),)
                    new_stack = stack + ((name_path, outer.start_byte, outer.end_byte),)
                    for ch in value.children:
                        visit(ch, new_scopes, new_stack)
                    return
            # non-function initializer: not a symbol, but walk for refs/nested
            for ch in decl.children:
                visit(ch, scopes, stack)

        def visit(node: Node, scopes: tuple, stack: tuple) -> None:
            ntype = node.type
            if ntype == "export_statement":
                decl = node.child_by_field_name("declaration")
                if decl is not None and decl.type in _DECL_TYPES:
                    emit_decl(decl, scopes, stack, outer=node)
                elif decl is not None and decl.type in _LEX_DECLS:
                    for ch in decl.children:
                        if ch.type == "variable_declarator":
                            declarator_symbol(ch, scopes, stack, outer=node)
                else:
                    for ch in node.children:
                        visit(ch, scopes, stack)
                return
            if ntype in _DECL_TYPES:
                emit_decl(node, scopes, stack, outer=node)
                return
            if ntype == "variable_declarator":
                declarator_symbol(node, scopes, stack, outer=node)
                return
            if ntype == "call_expression":
                fn = node.child_by_field_name("function")
                if fn is not None and fn.type in ("identifier", "member_expression"):
                    refs.append(
                        ExtractedRef(
                            # member chains may span lines: canonicalize so
                            # the stored name is single-line (bug e82ec42)
                            target_name=canonical_target(_text(fn)),
                            kind="call" if fn.type == "identifier" else "attribute_call",
                            start_byte=node.start_byte,
                            end_byte=node.end_byte,
                            in_symbol=stack[-1][0] if stack else None,
                        )
                    )
                for ch in node.children:
                    visit(ch, scopes, stack)
                return
            if ntype == "new_expression":
                ctor = node.child_by_field_name("constructor")
                if ctor is not None and ctor.type == "identifier":
                    refs.append(
                        ExtractedRef(
                            target_name=canonical_target(_text(ctor)),
                            kind="call",  # constructor use
                            start_byte=node.start_byte,
                            end_byte=node.end_byte,
                            in_symbol=stack[-1][0] if stack else None,
                        )
                    )
                for ch in node.children:
                    visit(ch, scopes, stack)
                return
            if ntype == "import_statement":
                imports.extend(_import_from_node(node))
                return
            for ch in node.children:
                visit(ch, scopes, stack)

        visit(tree.root_node, (), ())
        return symbols, refs, imports

    # --- resolution capabilities (language-abstraction.md §2) --------------
    # Impl lives in zhao.resolve_ts; imported lazily so this module (loaded
    # during registry bootstrap) never imports resolve_ts at module scope.

    def analyze(self, tree: Tree) -> Analysis:
        from zhao.resolve_ts import analyze_exports

        return Analysis(analyze_bindings(tree), analyze_imports(tree), analyze_exports(tree))

    def module_candidates(self, file: str, module: str) -> list[str]:
        from zhao.resolve_ts import ts_module_candidates

        return ts_module_candidates(file, module)

    def map_module(self, file: str, module: str, exists) -> str | None:
        # Selection algorithm stays language-neutral in core (first-present,
        # frozen m1.2); this is the polymorphic dispatch seam.
        from zhao.resolve_modules import _map_ts_module

        return _map_ts_module(file, module, exists)

    def target_ids(self, file: str, name: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
        from zhao.resolve_ts import ts_target_ids

        return ts_target_ids(file, name, plain_ids, analysis_for, hop_mapper)


def _symbol_parts(node: Node):
    """(name_node, body_node, kind) for a declaration node, per m1.2.md §3."""
    t = node.type
    if t == "function_declaration":
        return node.child_by_field_name("name"), node.child_by_field_name("body"), "function"
    if t == "generator_function_declaration":
        return node.child_by_field_name("name"), node.child_by_field_name("body"), "function"
    if t == "enum_declaration":
        return node.child_by_field_name("name"), node.child_by_field_name("body"), "enum"
    if t == "internal_module":
        return node.child_by_field_name("name"), node.child_by_field_name("body"), "namespace"
    if t == "class_declaration":
        return node.child_by_field_name("name"), node.child_by_field_name("body"), "class"
    if t == "method_definition":
        return node.child_by_field_name("name"), node.child_by_field_name("body"), "method"
    if t == "interface_declaration":
        return node.child_by_field_name("name"), node.child_by_field_name("body"), "interface"
    if t == "type_alias_declaration":
        return node.child_by_field_name("name"), node.child_by_field_name("value"), "type"
    return None, None, ""


def _import_from_node(node: Node) -> list[ExtractedImport]:
    """One import_statement -> one ExtractedImport (import type included)."""
    module = _module_string(node.child_by_field_name("source"))
    names: list[str] = []
    source_names: list[str] = []
    alias: str | None = None
    for ch in node.children:
        if ch.type != "import_clause":
            continue
        for c2 in ch.children:
            if c2.type == "identifier":
                # default import: bound local name, original export "default"
                names.append(_text(c2))
                source_names.append("default")
            elif c2.type == "namespace_import":
                for c3 in c2.children:
                    if c3.type == "identifier":
                        alias = _text(c3)
            elif c2.type == "named_imports":
                for spec in c2.children:
                    if spec.type != "import_specifier":
                        continue
                    nm = spec.child_by_field_name("name")
                    al = spec.child_by_field_name("alias")
                    if nm is not None:
                        names.append(_text(al) if al is not None else _text(nm))
                        source_names.append(_text(nm))
    return [ExtractedImport(module, names, source_names, alias)]


def analyze_imports(tree: Tree) -> list[tuple[int, int, ExtractedImport]]:
    """Import sites (start_byte, end_byte, ExtractedImport) in source order.

    Lets the resolver scope-limit conflict checks (m1.2.md §5b.3). TS import
    declarations are module-level, so their enclosing function scope is None.
    """
    out: list[tuple[int, int, ExtractedImport]] = []

    def visit(node: Node) -> None:
        if node.type == "import_statement":
            for imp in _import_from_node(node):
                out.append((node.start_byte, node.end_byte, imp))
            return
        for ch in node.children:
            visit(ch)

    visit(tree.root_node)
    return out


# TSExports + analyze_exports live in zhao.resolve_ts (the TS pack's
# resolution impl module, language-abstraction.md §2); TypeScriptPack.analyze
# imports them from there.


# --- rule-0 binding analysis (m1.2.md §3, m1.md §3.5) ----------------------


@dataclass(frozen=True)
class FunctionScope:
    start_byte: int
    end_byte: int
    names: frozenset[str]
    has_star: bool = False  # TS has no wildcard imports; kept for shape parity


@dataclass(frozen=True)
class Bindings:
    module_defs: dict[str, int]  # module-level function/class/interface/type counts
    module_other: dict[str, int]  # other module-level bindings (const/let/var, for, ...)
    functions: tuple[FunctionScope, ...]
    classes: tuple = ()  # TS class-body names do not shadow bare refs; not tracked


class _Scope:
    __slots__ = ("kind", "names")

    def __init__(self, kind: str, names: set[str] | None = None):
        self.kind = kind
        self.names = names if names is not None else set()


def _target_names(node: Node | None):
    if node is None:
        return
    t = node.type
    if t == "identifier" or t == "shorthand_property_identifier_pattern":
        yield _text(node)
        return
    if t in _PATTERN_TYPES:
        for ch in node.children:
            yield from _target_names(ch)
        return
    if t == "variable_declarator":
        yield from _target_names(node.child_by_field_name("name"))
        return
    if t in _LEX_DECLS:
        for ch in node.children:
            if ch.type == "variable_declarator":
                yield from _target_names(ch)
        return


def _param_names(params: Node | None) -> set[str]:
    out: set[str] = set()
    if params is None:
        return out

    def rec(n: Node) -> None:
        if n.type == "identifier":
            out.add(_text(n))
            return
        if n.type in ("required_parameter", "optional_parameter"):
            for name in _target_names(n.child_by_field_name("pattern")):
                out.add(name)
            return  # skip type annotation / default value expressions
        for ch in n.children:
            rec(ch)

    rec(params)
    return out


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
        if ntype in (
            "function_declaration",
            "generator_function_declaration",
            "class_declaration",
            "interface_declaration",
            "type_alias_declaration",
            "enum_declaration",
            "internal_module",
        ):
            nm = node.child_by_field_name("name")
            if nm is not None:
                define(_text(nm), scope)
            if ntype in ("function_declaration", "generator_function_declaration"):
                inner = _Scope("function", _param_names(node.child_by_field_name("parameters")))
                functions.append((node.start_byte, node.end_byte, inner))
                for ch in node.children:
                    visit(ch, inner)
            elif ntype in ("class_declaration", "enum_declaration", "internal_module"):
                inner = _Scope("class")  # contain body bindings (no module leak)
                for ch in node.children:
                    visit(ch, inner)
            else:
                # interface/type: type-level only, no runtime bindings
                for ch in node.children:
                    visit(ch, scope)
            return
        if ntype in ("function_expression", "arrow_function", "method_definition"):
            params = node.child_by_field_name("parameters")
            if params is None:
                params = node.child_by_field_name("parameter")
            inner = _Scope("function", _param_names(params))
            functions.append((node.start_byte, node.end_byte, inner))
            for ch in node.children:
                visit(ch, inner)
            return
        if ntype in _LEX_DECLS:
            for ch in node.children:
                if ch.type == "variable_declarator":
                    for name in _target_names(ch.child_by_field_name("name")):
                        bind(name, scope)
                    val = ch.child_by_field_name("value")
                    if val is not None:
                        visit(val, scope)
            return
        if ntype == "for_in_statement":
            for name in _target_names(node.child_by_field_name("left")):
                bind(name, scope)
            for ch in node.children:
                visit(ch, scope)
            return
        if ntype == "for_statement":
            # the initializer (a lexical/variable declaration) binds in this scope
            for ch in node.children:
                visit(ch, scope)
            return
        if ntype == "catch_clause":
            for name in _target_names(node.child_by_field_name("parameter")):
                bind(name, scope)
            for ch in node.children:
                visit(ch, scope)
            return
        if ntype == "import_statement":
            # module-level imports are step-2 material, NOT rule-0 bindings
            return
        for ch in node.children:
            visit(ch, scope)

    visit(tree.root_node, None)
    return Bindings(
        dict(module_defs),
        dict(module_other),
        tuple(FunctionScope(s, e, frozenset(sc.names), False) for s, e, sc in functions),
        (),
    )
