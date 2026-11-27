"""Elixir language pack (bug f6fc93e, docs/specs/elixir-pack.md).

Fourth pack on the frozen contract, following the Go pack's shape. Grammar
facts are probed against tree-sitter-elixir 0.3.5 (see elixir_resolve);
Elixir alias/nesting/defp semantics were verified empirically against
Elixir 1.20.4 / OTP 29 (spec §3.4):

- aliases bind per module and are inherited by syntactically nested
  defmodules; the nested module's short name binds in the enclosing module;
  nested modules do NOT see the parent's functions bare (dotted module
  name_paths make the frozen rule-1 prefix check model this exactly);
- unbound single-segment qualifiers are top-level modules; dotted ones are
  absolute;
- a qualified call can never reach a defp (refused in target_ids).

ONE walk (``_walk``) computes symbols, refs, imports, resolution sites and
bindings, so extract() and analyze() cannot drift apart — the graph-backed
and bulk paths share the identical output by construction.

Conventions: module name_path = the full dotted name (one segment);
functions ``Mod/name/arity`` (multi-clause merged); attributes
``Mod/@name``; qualified call refs are dot-free ``qualifier__name/arity``
with per-call virtual import sites (Go precedent) so the frozen core
resolves them through rule 2; clause heads emit refs on the name
identifier, which makes rename cover every clause. Noise budget: auto-import
bare calls are dropped and stdlib/dep remotes are ``external_call`` —
see zhao.packs.elixir_noise (bug 5f38e6d, issue #22).
"""

from collections import Counter

from tree_sitter import Node, Tree

from zhao.packs import (BODY_AMBIGUOUS, EXTERNAL_REF_KIND, Analysis,
                        ExtractedImport, ExtractedRef, ExtractedSymbol,
                        Extraction, remember_source)
from zhao.packs.elixir_resolve import (
    _ARG_PUNCT, _DEF_KEYWORDS, _DIRECTIVES, _KINDS, _METADATA_ATTRS, Bindings,
    ClassScope, FunctionScope, alias_bindings, arguments, call_arity,
    clause_body_range, default_positions, directive_module, do_block, head_of,
    module_body_range, module_candidates as _ex_module_candidates,
    module_name_of, param_names, qualified_target, resolve_qualifier,
    target_ids as _ex_target_ids, text,
)
from zhao.packs.elixir_resolve import LOCAL_HOP, _Result, _Sym, _dotfree
from zhao.packs.elixir_noise import (KERNEL_AUTOIMPORTS, drop_autoimport_noise,
                                     is_external_module)


def _walk(tree: Tree) -> _Result:
    """The single structural walk shared by extract() and analyze()."""
    funcs: dict[tuple[int, str, int], _Sym] = {}
    attrs: dict[tuple[int, str], _Sym] = {}
    modules: list[_Sym] = []
    refs: list[ExtractedRef] = []
    imports: list[ExtractedImport] = []
    sites: list[tuple[int, int, ExtractedImport]] = []
    function_scopes: list[FunctionScope] = []
    class_scopes: list[ClassScope] = []
    private: set[str] = set()
    funcs_table: dict[str, dict[int, set[int]]] = {}
    module_defs: Counter = Counter()
    module_other: Counter = Counter()

    module_np: str | None = None
    module_start = 0  # each concrete defmodule owns its clause and attribute groups
    aliases: dict[str, str] = {}
    ambiguous: set[str] = set()
    stack: list[str] = []
    scope_names: set[str] = set()  # current module's plain scope names
    # bug 5f38e6d: (refs_idx, sites_idx, funcs_table base) of bare calls /
    # bare captures of auto-imported names; resolved after the full walk.
    deferred: list[tuple[int, int | None, str]] = []

    def emit_import(node: Node, imp: ExtractedImport) -> None:
        imports.append(imp)
        sites.append((node.start_byte, node.end_byte, imp))

    def bind_alias(short: str, mod: str) -> None:
        nonlocal aliases, ambiguous, scope_names
        if short in ambiguous:
            return
        if short in aliases and aliases[short] != mod:
            ambiguous.add(short)  # two different modules: refuse (zero-FP)
            return
        aliases[short] = mod
        scope_names.add(short)
        module_other[short] += 1

    def in_symbol():
        return stack[-1] if stack else None

    def walk_call_children(node: Node) -> None:
        args = arguments(node)
        if args is not None:
            for ch in args.children:
                visit(ch)
        db = do_block(node)
        if db is not None:
            for ch in db.children:
                if ch.type not in ("do", "end"):
                    visit(ch)

    def visit(node: Node, piped: bool = False) -> None:
        nonlocal module_np, aliases, ambiguous, scope_names
        ntype = node.type
        if ntype == "call":
            tgt = node.child_by_field_name("target")
            if tgt is not None and tgt.type == "identifier":
                kw = text(tgt)
                if kw == "defmodule":
                    visit_module(node)
                elif kw in _DEF_KEYWORDS:
                    visit_def(node, kw)
                elif kw in _DIRECTIVES:
                    visit_directive(node, kw)
                else:
                    # bare call: dot-free module-qualified np (the core
                    # refuses dotted targets — resolve.py "." pre-check;
                    # identity for single-segment modules). Rule 1 cannot
                    # match an arity-suffixed np, so bare-family refs resolve
                    # through the per-call local: site (rule 2, own file).
                    arity = call_arity(node) + (1 if piped else 0)
                    np_ = f"{module_np}/{kw}/{arity}" if module_np else f"{kw}/{arity}"
                    refs.append(
                        ExtractedRef(_dotfree(np_), "call",
                                     node.start_byte, node.end_byte, in_symbol())
                    )
                    if module_np is not None:
                        sites.append((node.start_byte, node.end_byte,
                                      ExtractedImport(module_np, [_dotfree(np_)],
                                                      [LOCAL_HOP + np_], None)))
                        if kw in KERNEL_AUTOIMPORTS:  # bug 5f38e6d (§3.6)
                            deferred.append((len(refs) - 1, len(sites) - 1,
                                             f"{module_np}/{kw}"))
                    walk_call_children(node)
                return
            if tgt is not None and tgt.type == "dot":
                visit_qualified(node, tgt, piped)
                return
            walk_call_children(node)
            return
        if ntype == "unary_operator":
            op = node.child_by_field_name("operator")
            opt = text(op) if op is not None else ""
            if opt == "@":
                visit_attribute(node)
                return
            if opt == "&":
                visit_capture(node)
                return
            for ch in node.children:
                visit(ch)
            return
        if ntype == "binary_operator":
            op = node.child_by_field_name("operator")
            if op is not None and text(op) == "|>":
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if left is not None:
                    visit(left)
                if right is not None:
                    visit(right, True)  # pipe injects the piped value: arity + 1
                return
            for ch in node.children:
                visit(ch)
            return
        if ntype == "identifier":
            if text(node) == "__MODULE__" and module_np is not None:
                refs.append(ExtractedRef("__MODULE__", "call",
                                         node.start_byte, node.end_byte, in_symbol()))
                sites.append((node.start_byte, node.end_byte,
                              ExtractedImport(module_np, ["__MODULE__"],
                                              [module_np], None)))
            return
        for ch in node.children:
            visit(ch)

    # --- definitions ---------------------------------------------------------

    def visit_module(node: Node) -> None:
        nonlocal module_np, module_start, aliases, ambiguous, scope_names
        name = module_name_of(node)
        if name is None:
            for ch in node.children:
                visit(ch)
            return
        full = f"{module_np}.{name}" if module_np else name
        dbs, dbe = module_body_range(node)
        modules.append(_Sym(full, "module", node.start_byte, node.end_byte, dbs, dbe))
        db = do_block(node)
        scope_start = db.start_byte if db is not None else node.start_byte
        scope_end = db.end_byte if db is not None else node.end_byte
        first_seg = name.split(".", 1)[0]
        if module_np is not None:
            # the nested module's short name binds in the enclosing module
            bind_alias(first_seg, f"{module_np}.{first_seg}")
        else:
            module_other[first_seg] += 1
        stack.append(full)
        old_np, old_start = module_np, module_start
        old_map, old_amb, old_names = aliases, ambiguous, scope_names
        module_np, module_start = full, node.start_byte
        aliases, ambiguous, scope_names = dict(old_map), set(old_amb), set(old_names)
        if db is not None:
            for ch in db.children:
                if ch.type not in ("do", "end"):
                    visit(ch)
        class_scopes.append(ClassScope(scope_start, scope_end, full,
                                       frozenset(scope_names)))
        function_scopes.append(FunctionScope(scope_start, scope_end, frozenset()))
        module_np, module_start = old_np, old_start
        aliases, ambiguous, scope_names = old_map, old_amb, old_names
        stack.pop()

    def visit_def(node: Node, kw: str) -> None:
        name_node, head, arity = head_of(node)
        if name_node is None:
            for ch in node.children:
                visit(ch)
            return
        name = text(name_node)
        # Module-less defs (bare insert_adjacent snippets, invalid top-level)
        # emit ``name/arity`` — the module-less shape above (bug 0386dbb).
        np = f"{module_np}/{name}/{arity}" if module_np else f"{name}/{arity}"
        key = (module_start, name, arity)
        dbs, dbe, dbstatus = clause_body_range(node)
        rec = funcs.get(key)
        if rec is None:
            funcs[key] = _Sym(np, _KINDS[kw], node.start_byte, node.end_byte,
                              dbs, dbe, dbstatus)
            module_defs[name] += 1
            if kw in ("defp", "defmacrop"):
                private.add(np)
            base = f"{module_np}/{name}" if module_np else name
            funcs_table.setdefault(base, {})[arity] = set(
                default_positions(head)
            )
        else:
            rec.end = node.end_byte  # multi-clause merge: span to the last clause
            # one body range would cover the clauses between (other defs too):
            # the first clause's offsets stay (real bytes); writers refuse
            # on the status (BODY_AMBIGUOUS), never on the offsets
            rec.body_status = BODY_AMBIGUOUS
        # every clause head is a USES site of its symbol (rename coverage).
        # Single-segment modules: target == np and NO site — rule 1 resolves
        # it (np == t, the head sits in its own scope path). Dotted modules:
        # the target is the dot-free encoding (the core refuses dotted
        # targets), which never np-matches, so a local: site resolves it
        # through rule 2 (module -> own conventional file).
        head_target = _dotfree(np)
        refs.append(ExtractedRef(head_target, "call",
                                 name_node.start_byte, name_node.end_byte, np))
        if "." in np:
            sites.append((name_node.start_byte, name_node.end_byte,
                          ExtractedImport(module_np, [head_target],
                                          [LOCAL_HOP + np], None)))
        function_scopes.append(
            FunctionScope(node.start_byte, node.end_byte, param_names(head))
        )
        stack.append(np)
        # walk guards + body, but never the head call itself (it is the
        # definition, not a ref)
        args = arguments(node)
        if args is not None:
            first = True
            for ch in args.children:
                if ch.type in _ARG_PUNCT:
                    continue
                if first:
                    first = False
                    if ch.type == "binary_operator":
                        guard = ch.child_by_field_name("right")
                        if guard is not None:
                            visit(guard)
                    continue
                visit(ch)
        db = do_block(node)
        if db is not None:
            for ch in db.children:
                if ch.type not in ("do", "end"):
                    visit(ch)
        stack.pop()

    def visit_directive(node: Node, kw: str) -> None:
        if kw == "alias":
            for short, mod in alias_bindings(node):
                emit_import(node, ExtractedImport(mod, [], [], short))
                bind_alias(short, mod)
        else:
            mod = directive_module(node)
            if mod:
                emit_import(node, ExtractedImport(mod, [], [], None))
        args = arguments(node)
        if args is not None:
            for ch in args.children:
                visit(ch)

    def visit_attribute(node: Node) -> None:
        operand = node.child_by_field_name("operand")
        if operand is None:
            return
        if operand.type == "identifier":
            # READ: @name — a same-module ref to the attribute symbol.
            # Single-segment modules: rule 1 (np == t, no site); dotted
            # modules: dot-free target + local: site through rule 2.
            if module_np is not None:
                np_ = f"{module_np}/@{text(operand)}"
                read_target = _dotfree(np_)
                refs.append(
                    ExtractedRef(read_target, "call",
                                 node.start_byte, node.end_byte, in_symbol())
                )
                if "." in np_:
                    sites.append((node.start_byte, node.end_byte,
                                  ExtractedImport(module_np, [read_target],
                                                  [LOCAL_HOP + np_], None)))
            return
        if operand.type != "call":
            for ch in node.children:
                visit(ch)
            return
        name_node = operand.child_by_field_name("target")
        if name_node is None or name_node.type != "identifier":
            for ch in node.children:
                visit(ch)
            return
        name = text(name_node)
        args = arguments(operand)
        if name == "behaviour":
            mod = directive_module(operand)
            if mod is not None:
                emit_import(node, ExtractedImport(mod, [], [], None))
            return  # metadata: no refs from the value
        if name in _METADATA_ATTRS:
            return  # doc/spec/type metadata: no symbol, no refs from the value
        if module_np is not None:
            key = (module_start, name)
            body = (args.start_byte, args.end_byte) if args is not None else (
                node.start_byte, node.end_byte
            )
            rec = attrs.get(key)
            if rec is None:
                attrs[key] = _Sym(f"{module_np}/@{name}", "attribute",
                                  node.start_byte, node.end_byte, body[0], body[1])
                scope_names.add(name)
                module_other[name] += 1
            else:  # re-assigned attribute: last value is the effective body
                rec.end = node.end_byte
                rec.body_start, rec.body_end = body
        if args is not None:
            for ch in args.children:
                visit(ch)

    # --- references ----------------------------------------------------------

    def visit_qualified(node: Node, dot: Node, piped: bool) -> None:
        left = dot.child_by_field_name("left")
        right = dot.child_by_field_name("right")
        arity = call_arity(node) + (1 if piped else 0)
        if right is None:
            # anonymous function call f.(:ok): nameless, dynamic — no ref.
            # The receiver may itself end in a field access (X.f(a).g.(b)):
            # descend into it so the inner call is not dropped (bug 557e08d).
            if left is not None:
                visit(left)
            walk_call_children(node)
            return
        fname = text(right)
        qual = text(left) if left is not None else ""
        if left is not None and left.type == "call":
            # X.f(a).g — the trailing .g is a map read on the call result:
            # no ref, descend so the inner remote call is extracted (bug
            # 557e08d). X.f(a).g(b) IS dispatch: attribute_call, like the
            # variable-receiver case.
            visit(left)
            if arguments(node) is not None or do_block(node) is not None:
                refs.append(ExtractedRef(fname, "attribute_call",
                                         node.start_byte, node.end_byte,
                                         in_symbol()))
            walk_call_children(node)
            return
        if left is not None and left.type == "identifier":
            if qual == "__MODULE__" and module_np is not None:
                encoded = qualified_target(module_np, fname, arity)
                source_np = f"{module_np}/{fname}/{arity}"
                refs.append(ExtractedRef(encoded, "call",
                                         node.start_byte, node.end_byte, in_symbol()))
                sites.append((node.start_byte, node.end_byte,
                              ExtractedImport(module_np, [encoded], [source_np], qual)))
            else:
                # a variable holding a module/function: dynamic, reported
                refs.append(ExtractedRef(fname, "attribute_call",
                                         node.start_byte, node.end_byte, in_symbol()))
            walk_call_children(node)
            return
        mod = None
        if left is not None and left.type == "alias":
            # dotted => absolute; ambiguous => refuse; unbound => top-level
            mod = resolve_qualifier(qual, aliases, ambiguous)
        elif left is not None and left.type == "atom":
            mod = qual  # erlang module: candidates [] => unresolved
        if mod is None:
            refs.append(ExtractedRef(fname, "attribute_call",
                                     node.start_byte, node.end_byte, in_symbol()))
            walk_call_children(node)
            return
        encoded = qualified_target(qual, fname, arity)
        # bug 5f38e6d (§3.7): stdlib/dep/Erlang remote calls are external, not
        # broken-call noise; the site stays so a repo DEFINING the module
        # still resolves (zero-FP).
        kind = EXTERNAL_REF_KIND if is_external_module(mod) else "call"
        refs.append(ExtractedRef(encoded, kind,
                                 node.start_byte, node.end_byte, in_symbol()))
        sites.append((node.start_byte, node.end_byte,
                      ExtractedImport(mod, [encoded], [f"{mod}/{fname}/{arity}"], qual)))
        walk_call_children(node)

    def visit_capture(node: Node) -> None:
        operand = node.child_by_field_name("operand")
        if operand is not None and operand.type == "binary_operator":
            op = operand.child_by_field_name("operator")
            left = operand.child_by_field_name("left")
            right = operand.child_by_field_name("right")
            if (
                op is not None
                and text(op) == "/"
                and right is not None
                and right.type == "integer"
                and left is not None
            ):
                arity = int(text(right))
                if left.type == "identifier":
                    if module_np is not None:
                        np_ = f"{module_np}/{text(left)}/{arity}"
                        refs.append(ExtractedRef(_dotfree(np_), "call",
                                                 node.start_byte, node.end_byte,
                                                 in_symbol()))
                        sites.append((node.start_byte, node.end_byte,
                                      ExtractedImport(module_np, [_dotfree(np_)],
                                                      [LOCAL_HOP + np_], None)))
                        if text(left) in KERNEL_AUTOIMPORTS:  # bug 5f38e6d
                            deferred.append((len(refs) - 1, len(sites) - 1,
                                             f"{module_np}/{text(left)}"))
                    else:
                        refs.append(ExtractedRef(f"{text(left)}/{arity}", "call",
                                                 node.start_byte, node.end_byte,
                                                 in_symbol()))
                    return
                if left.type == "call":
                    ltgt = left.child_by_field_name("target")
                    if ltgt is not None and ltgt.type == "dot":
                        lleft = ltgt.child_by_field_name("left")
                        lright = ltgt.child_by_field_name("right")
                        if lleft is not None and lleft.type == "alias" and lright is not None:
                            qual, fname = text(lleft), text(lright)
                            mod = resolve_qualifier(qual, aliases, ambiguous)
                            if mod is not None:
                                encoded = qualified_target(qual, fname, arity)
                                kind = (EXTERNAL_REF_KIND
                                        if is_external_module(mod)
                                        else "call")  # bug 5f38e6d (§3.7)
                                refs.append(ExtractedRef(
                                    encoded, kind, node.start_byte, node.end_byte,
                                    in_symbol()))
                                sites.append((node.start_byte, node.end_byte,
                                              ExtractedImport(
                                                  mod, [encoded],
                                                  [f"{mod}/{fname}/{arity}"], qual)))
                                return
        for ch in node.children:
            visit(ch)

    visit(tree.root_node)

    # bug 5f38e6d: drop auto-import bare-call noise the module never defines
    drop_autoimport_noise(refs, sites, deferred, funcs_table)

    out = _Result()
    out.symbols = sorted(
        list(modules) + list(funcs.values()) + list(attrs.values()),
        key=lambda s: s.start,
    )
    out.symbols = [s.frozen() for s in out.symbols]
    out.refs = refs
    out.imports = imports
    out.sites = sorted(sites, key=lambda s: s[0])
    out.bindings = Bindings(
        module_defs=dict(module_defs),
        module_other=dict(module_other),
        functions=tuple(function_scopes),
        classes=tuple(class_scopes),
        private=frozenset(private),
        funcs={k: {a: frozenset(d) for a, d in v.items()} for k, v in funcs_table.items()},
    )
    return out


