"""Elixir module references: extraction + rename-site helpers (bug 2504510).

tree-sitter-elixir 0.3.5 lexes a capitalized module path (``Foo``, ``A.B``)
as ONE ``alias`` node, so a module name appears in code positions the call
walk never treats as a ref: ``alias Foo``, ``alias Foo, as: X``,
``Foo.a(1)`` qualifiers, ``%Foo{}`` structs, ``use``/``import``/``require``/
``@behaviour``/``@impl`` arguments and ``&Foo.a/1`` captures. The walk emits
one ref per alias token in a reference position, targeting the module
symbol, so a module rename collects cross-file USES edges.

Ref targets carry the ``mod:`` prefix on the dot-free name_path. The plain
name is unusable: ``alias Foo`` records ``Foo`` in ``Bindings.module_other``
and rule 0c would refuse every ref named ``Foo`` in that file. ``:`` cannot
occur in an Elixir identifier, and a trailing ``/``-segment of a stored
name_path is an arity, a name or ``@name`` — never ``mod:X`` — so rule 1
cannot mis-bind the target and rules 0a-0c stay no-ops (spec §5).

Each ref also carries a virtual import site (module -> dotted name_path ->
symbol id) so the frozen rule-2 engine resolves it through the pack's
conventional-file candidates; an unmappable module stays unresolved (zero
FP) and the core-side whole-word scan refuses a strict rename instead of
going partial.

``visit_capture`` moved here from ``zhao.packs.elixir._walk`` for the
≤500-line file rule (language-abstraction.md §4); its behaviour is
unchanged except for the added module ref of the capture qualifier.
"""

from tree_sitter import Node

from zhao.packs import EXTERNAL_REF_KIND, ExtractedImport, ExtractedRef
from zhao.packs.elixir_noise import (KERNEL_AUTOIMPORTS, is_external_module)
from zhao.packs.elixir_resolve import (
    LOCAL_HOP,
    _dotfree,
    first_argument,
    qualified_target,
    resolve_qualifier,
    text,
)

MODULE_REF = "mod:"


def module_ref_target(mod: str) -> str:
    """Ref target of a reference to the module ``mod`` (a full dotted name)."""
    return MODULE_REF + _dotfree(mod)


def emit_module_ref(mod: str, node: Node, enc: str | None,
                    refs: list, sites: list) -> None:
    """One module ref + its virtual import site for the alias token ``node``.

    bug 5f38e6d: a ref to a stdlib/dep/Erlang module is marked external (it
    never names a repo symbol) — the site stays, so a repo that defines the
    module still resolves (zero-FP)."""
    t = module_ref_target(mod)
    kind = EXTERNAL_REF_KIND if is_external_module(mod) else "call"
    refs.append(ExtractedRef(t, kind, node.start_byte, node.end_byte, enc))
    sites.append((node.start_byte, node.end_byte,
                  ExtractedImport(mod, [t], [mod], None)))


def directive_module_nodes(call: Node) -> list[tuple[str, Node]]:
    """(written module path, referencing node) pairs of an alias/use/import/
    require directive argument. Grouped ``alias P.{A, B}`` yields the prefix
    only: a bare member token is not a top-level module name (its full path
    is ``P.member``), so renaming a grouped member refuses conservatively."""
    first = first_argument(call)
    if first is None:
        return []
    if first.type == "alias":
        return [(text(first), first)]
    if first.type == "dot":
        left = first.child_by_field_name("left")
        if left is not None and left.type == "alias":
            return [(text(left), left)]
    return []


def reference_segment_range(node: Node, old: bytes,
                            own: bytes | None) -> tuple[int, int] | None:
    """The bytes a MODULE rename rewrites inside an alias token.

    ``old`` is the renamed module's name_path (a dotted name for dotted
    modules); ``own`` is what the module's OWN defmodule writes: the full
    ``A.B`` for an explicit dotted definition, or the short ``Inner`` of a
    nested ``defmodule``. A token spelling the full path keeps the enclosing
    prefix when the definition is nested (``alias Outer.Inner`` ->
    ``alias Outer.Other``) and is replaced whole otherwise. A token bound
    by ``alias X, as: Y`` (text ``Y``) matches neither: the rewritten
    directive rebinds it, and the core-side whole-word scan refuses rather
    than leaving a half-renamed qualifier (bug 2504510).
    """
    if node.type != "alias" or not own:
        return None
    if node.text == old:
        if own == old:
            return node.start_byte, node.end_byte
        if node.text.endswith(b"." + own):
            return node.end_byte - len(own), node.end_byte
        return None
    if own != old and node.text == own:  # implicit short use inside the parent
        return node.start_byte, node.end_byte
    return None


def visit_capture(node: Node, visit, module_np: str | None,
                  aliases: dict[str, str], ambiguous: set[str],
                  refs: list, sites: list, in_symbol, deferred=None) -> None:
    """``&fun/arity`` captures: a local bare capture, a qualified remote one,
    and the module ref of a qualified capture's qualifier (bug 2504510).

    bug 5f38e6d: a bare capture of an auto-imported name joins the walk's
    deferred list (dropped unless the module defines it); a remote capture
    into a stdlib/dep module is marked external_call."""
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
                    if deferred is not None and text(left) in KERNEL_AUTOIMPORTS:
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
                            emit_module_ref(mod, lleft, in_symbol(), refs, sites)
                            encoded = qualified_target(qual, fname, arity)
                            kind = (EXTERNAL_REF_KIND if is_external_module(mod)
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
