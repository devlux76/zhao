"""Elixir ``defdelegate`` edges (bug:6de908c).

``defdelegate name(args), to: Target [, as: other]`` defines the function
``Mod/name/arity`` exactly like ``def`` (elixir.py routes it through
visit_def); this module adds the edge from that delegate to the target
``Target.other/arity``, so ``impact``/``uses`` of the target reach the
delegate and callers of the delegate resolve through the target's module.

The edge is a dot-free qualified ref plus a virtual import site, the same
shape visit_qualified emits for ``Target.other(args)``. The ref span is the
``as:`` atom when present, else the delegate's name identifier. Without
``as:`` that token names the delegate AND calls ``Target.name``, so zhao
rename treats it as a multi-target token: renaming the target never
rewrites the facade line (it would silently rename the facade function),
and renaming the delegate refuses with scope_uncertain (bug:6de908c).
"""

from tree_sitter import Node

from zhao.packs import EXTERNAL_REF_KIND, ExtractedImport, ExtractedRef
from zhao.packs.elixir_noise import is_external_module
from zhao.packs.elixir_resolve import arguments, qualified_target, text


def _keyword_values(call: Node) -> dict[str, Node]:
    """``{"to": value_node, "as": value_node}`` from the trailing keyword list."""
    out: dict[str, Node] = {}
    args = arguments(call)
    if args is None:
        return out
    for ch in args.children:
        if ch.type != "keywords":
            continue
        for pair in ch.children:
            if pair.type == "pair" and len(pair.children) >= 2:
                key = text(pair.children[0]).strip().rstrip(":")
                out[key] = pair.children[-1]
    return out


def delegate_target(
    call: Node,
    np: str,
    name_node: Node,
    arity: int,
    name: str,
    aliases: dict[str, str],
    ambiguous: set[str],
    refs: list[ExtractedRef],
    sites: list[tuple[int, int, ExtractedImport]],
) -> None:
    """Emit the delegate -> ``Target.(as|name)/arity`` ref and its site.

    Silent when ``to:`` is not a literal module alias (dynamic targets have
    no statically known callee), mirroring visit_qualified's refusals."""
    kws = _keyword_values(call)
    to = kws.get("to")
    if to is None or to.type != "alias":
        return
    qual = text(to)
    if "." in qual:
        mod = qual  # dotted qualifier is absolute
    elif qual in ambiguous:
        return  # bound to two modules in this module: refuse (zero-FP)
    else:
        mod = aliases.get(qual, qual)  # unbound => top-level module
    fname = name
    span_node = name_node
    as_node = kws.get("as")
    if as_node is not None and as_node.type == "atom":
        fname = text(as_node).lstrip(":")
        span_node = as_node
    encoded = qualified_target(qual, fname, arity)
    start, end = span_node.start_byte, span_node.end_byte
    # bug 5f38e6d (§3.7): a delegate into a stdlib/dep module is external
    kind = EXTERNAL_REF_KIND if is_external_module(mod) else "call"
    refs.append(ExtractedRef(encoded, kind, start, end, np))
    sites.append((start, end, ExtractedImport(mod, [encoded], [f"{mod}/{fname}/{arity}"], qual)))
