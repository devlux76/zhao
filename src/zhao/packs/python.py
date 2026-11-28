"""Python language pack (m1.md §3.2): symbols, refs, imports + binding analysis.

Extraction is tolerant: tree-sitter recovers from bad syntax with ERROR
regions, and every field access below is guarded, so extract() never raises
on malformed input. ERROR regions themselves are surfaced by read.diagnostics
via live reparse, not here.

``analyze_bindings`` supports conservative resolution rule 0 (m1.md §3.5):
it records module-level def/class vs other bindings, per-function-scope
bound names (parameters, assignment/for/with-as/except-as/walrus targets,
nested def/class names, comprehension for-targets in pseudo function-scopes,
match-case captures, imports inside the function scope) and class-body
bindings. Module-level import names are deliberately NOT bindings.
"""

from collections import Counter
from dataclasses import dataclass

import tree_sitter_python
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
from zhao.packs.checks import PYTHON_CHECK, CheckSpec
from zhao.packs.python_resolve import module_candidates as _py_module_candidates
from zhao.packs.python_resolve import reexport_ids
from zhao.packs.rename import (
    python_definition_name_range,
    python_rename_import_sites,
    reference_name,
)

_PARSER = Parser(Language(tree_sitter_python.language()))

_DEF_TYPES = ("function_definition", "class_definition")
_PATTERN_TYPES = ("tuple_pattern", "list_pattern", "pattern_list", "as_pattern_target")


def _text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


class PythonPack:
    language_id = "python"
    extensions = (".py",)
    rename_import_sites = staticmethod(python_rename_import_sites)

    def check_spec(self) -> CheckSpec:
        return PYTHON_CHECK

    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None:
        return python_definition_name_range(tree, byte, _DEF_TYPES)

    def reference_name_node(self, node: Node) -> Node | None:
        return reference_name(
            node, {"call": ("function",)}, {"attribute": "attribute"}, ("identifier",)
        )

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
                            # attribute chains may span lines: canonicalize so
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
            if ntype == "import_statement":
                imports.extend(_plain_imports(node))
                return
            if ntype == "import_from_statement":
                imports.extend(_from_imports(node))
                return
            for ch in node.children:
                visit(ch, scopes, stack)

        visit(tree.root_node, (), ())
        return symbols, refs, imports

    # --- resolution capabilities (language-abstraction.md §2) --------------

    def analyze(self, tree: Tree) -> Analysis:
        return Analysis(analyze_bindings(tree), analyze_imports(tree), None)

    def module_candidates(self, file: str, module: str) -> list[str]:
        return _py_module_candidates(file, module)

    def map_module(self, file: str, module: str, exists) -> str | None:
        # Selection algorithm stays language-neutral in core (exactly-one +
        # single-dot package guard); this is the polymorphic dispatch seam.
        from zhao.resolve_modules import _map_python_module

        return _map_python_module(file, module, exists)

    def target_ids(self, file: str, name: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
        return reexport_ids(file, name, plain_ids, analysis_for, hop_mapper)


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


# --- rule-0 binding analysis (m1.md §3.5) ----------------------------------


@dataclass(frozen=True)
class FunctionScope:
    start_byte: int
    end_byte: int
    names: frozenset[str]
    has_star: bool = False  # a function-local `from m import *` binds unknown names


@dataclass(frozen=True)
class ClassScope:
    start_byte: int
    end_byte: int
    name_path: str
    names: frozenset[str]


@dataclass(frozen=True)
class Bindings:
    module_defs: dict[str, int]  # module-level def/class counts per name
    module_other: dict[str, int]  # other module-level bindings per name
    functions: tuple[FunctionScope, ...]
    classes: tuple[ClassScope, ...] = ()  # class-body bindings (shadow in-body refs)


_COMP_TYPES = (
    "list_comprehension",
    "set_comprehension",
    "dictionary_comprehension",
    "generator_expression",
)


class _Scope:
    """Mutable binding accumulator for one function/class scope."""

    __slots__ = ("kind", "names", "has_star", "is_comp", "containing")

    def __init__(self, kind: str, names: set[str] | None = None):
        self.kind = kind
        self.names = names if names is not None else set()
        self.has_star = False
        self.is_comp = False  # comprehension pseudo-scope (PEP 572 walrus escapes it)
        self.containing = None  # enclosing scope, for walrus-in-comprehension


def analyze_bindings(tree: Tree) -> Bindings:
    module_defs: Counter = Counter()
    module_other: Counter = Counter()
    functions: list[tuple[int, int, _Scope]] = []  # frozen after the walk
    classes: list[tuple[int, int, str, set[str]]] = []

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

    def capture_names(node: Node):
        """Names bound by a match-case pattern (probed grammar).

        A single-segment dotted_name is a capture; multi-segment is a value
        pattern (no binding). class_pattern's leading dotted_name is the
        matched class, keyword_pattern's leading identifier the keyword —
        neither binds. as_pattern's trailing identifier (the alias) binds.
        """
        ntype = node.type
        if ntype == "dotted_name":
            ids = [ch for ch in node.children if ch.type == "identifier"]
            if len(ids) == 1:
                yield _text(ids[0])
            return
        if ntype == "class_pattern":
            for ch in node.children:
                if ch.type != "dotted_name":
                    yield from capture_names(ch)
            return
        if ntype == "keyword_pattern":
            for ch in node.children:
                if ch.type != "identifier":
                    yield from capture_names(ch)
            return
        if ntype == "as_pattern":
            for ch in node.children:
                if ch.type == "identifier":
                    yield _text(ch)
                else:
                    yield from capture_names(ch)
            return
        if ntype == "identifier":
            yield _text(node)
            return
        for ch in node.children:
            yield from capture_names(ch)

    def import_bound_names(node: Node):
        """Local names an import statement binds (function/class scopes only)."""
        if node.type == "import_statement":
            for ch in node.children:
                if ch.type == "dotted_name":
                    yield _text(ch).split(".")[0]  # `import x.y` binds x
                elif ch.type == "aliased_import":
                    nm = ch.child_by_field_name("name")
                    al = ch.child_by_field_name("alias")
                    if nm is not None:
                        yield _text(al) if al is not None else _text(nm).split(".")[0]
        else:  # import_from_statement
            mod = node.child_by_field_name("module_name")
            for ch in node.children:
                if mod is not None and ch.id == mod.id:
                    continue
                if ch.type == "dotted_name":
                    yield _text(ch)
                elif ch.type == "aliased_import":
                    nm = ch.child_by_field_name("name")
                    al = ch.child_by_field_name("alias")
                    if nm is not None:
                        yield _text(al) if al is not None else _text(nm)
                # wildcard binds unknown names: nothing trackable

    def visit(node: Node, scope, path: tuple) -> None:
        ntype = node.type
        if ntype == "decorated_definition":
            inner = node.child_by_field_name("definition")
            for ch in node.children:
                if inner is None or ch.id != inner.id:
                    visit(ch, scope, path)  # decorators evaluate in the enclosing scope
            if inner is not None:
                visit(inner, scope, path)
            return
        if ntype in _DEF_TYPES:
            nm = node.child_by_field_name("name")
            name = _text(nm) if nm is not None else None
            if name is not None:
                define(name, scope)
            if ntype == "function_definition":
                inner_scope = _Scope("function", param_names(node.child_by_field_name("parameters")))
                functions.append((node.start_byte, node.end_byte, inner_scope))
                new_path = path + (name,) if name is not None else path
                for ch in node.children:
                    visit(ch, inner_scope, new_path)
            else:
                inner_scope = _Scope("class")
                new_path = path + (name,) if name is not None else path
                classes.append(
                    (node.start_byte, node.end_byte, "/".join(new_path), inner_scope.names)
                )
                for ch in node.children:
                    visit(ch, inner_scope, new_path)
            return
        if ntype == "lambda":
            inner_scope = _Scope("function", param_names(node.child_by_field_name("parameters")))
            functions.append((node.start_byte, node.end_byte, inner_scope))
            for ch in node.children:
                visit(ch, inner_scope, path)
            return
        if ntype in _COMP_TYPES:
            # Comprehensions/genexps create a pseudo function-scope whose
            # bindings are the for_in_clause targets (m1.md §3.5 rule 0).
            # PEP 572: a walrus inside binds the CONTAINING scope, so remember
            # it (m1.2.md §5b.4); nested comps chain through to the real scope.
            inner_scope = _Scope("function")
            inner_scope.is_comp = True
            inner_scope.containing = scope
            for ch in node.children:
                if ch.type == "for_in_clause":
                    for name in target_names(ch.child_by_field_name("left")):
                        inner_scope.names.add(name)
            functions.append((node.start_byte, node.end_byte, inner_scope))
            for ch in node.children:
                visit(ch, inner_scope, path)
            return
        if ntype == "case_clause":
            # match-case capture patterns bind in the ENCLOSING scope; only
            # the pattern itself binds (guards/consequences are expressions).
            for ch in node.children:
                if ch.type == "case_pattern":
                    for name in capture_names(ch):
                        bind(name, scope)
                    break
        elif ntype in ("assignment", "augmented_assignment", "for_statement"):
            for name in target_names(node.child_by_field_name("left")):
                bind(name, scope)
        elif ntype == "named_expression":
            nm = node.child_by_field_name("name")
            if nm is not None:
                # PEP 572 (m1.2.md §5b.4): a walrus in a (possibly nested)
                # comprehension binds the containing scope of the OUTERMOST
                # comp, not the comp pseudo-scope. Walk up through comps.
                target_scope = scope
                while target_scope is not None and target_scope.is_comp:
                    target_scope = target_scope.containing
                for name in target_names(nm):
                    bind(name, target_scope)
        elif ntype in ("with_item", "except_clause"):
            for ch in node.children:
                if ch.type == "as_pattern":
                    al = ch.child_by_field_name("alias")
                    if al is not None:
                        for name in target_names(al):
                            bind(name, scope)
        elif ntype in ("import_statement", "import_from_statement"):
            # Module-level imports are step-2 material, NOT rule-0 bindings;
            # inside a function/class scope they DO bind (local shadow).
            if scope is not None:
                for name in import_bound_names(node):
                    bind(name, scope)
                # m1.2.md §5b.1: a function-local `from m import *` binds
                # unknown names -> mark the scope so ANY ref in it is uncertain.
                if ntype == "import_from_statement" and any(
                    ch.type == "wildcard_import" for ch in node.children
                ):
                    scope.has_star = True
            return
        for ch in node.children:
            visit(ch, scope, path)

    visit(tree.root_node, None, ())
    return Bindings(
        dict(module_defs),
        dict(module_other),
        tuple(FunctionScope(s, e, frozenset(sc.names), sc.has_star) for s, e, sc in functions),
        tuple(ClassScope(s, e, np, frozenset(n)) for s, e, np, n in classes),
    )
