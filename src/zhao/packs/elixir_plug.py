"""Plug callbacks and router route blocks for the Elixir pack (bug 461bea1).

``plug :guard`` / ``plug(:guard)`` in a module that explicitly uses
``Plug.Builder`` or ``Plug.Router`` compiles to a same-module ``guard(conn,
opts)`` call, so the atom is a resolved use (via the local hop). ``Plug.Router``
route macros with a body (``get "/x" do ... end`` or the one-line
``get "/x", opt: v, do: expr``) become ``route VERB path`` symbols. Their body
bytes/status come from the shared ``clause_body_range`` helper, and refs they
contain are re-attributed from the enclosing module to the route; refs already
owned by a nested symbol keep that owner. The macro call's own bare-call ref is
dropped (a route is not a function). ``Plug.Builder`` alone gets callback
recognition but never route symbols. ``forward(path, options)`` has no ``do``
body in Plug 1.20.4, so it is not a route verb here.
"""

from dataclasses import dataclass, field

from tree_sitter import Node

from zhao.packs import BODY_OK, ExtractedImport, ExtractedRef, ExtractedSymbol
from zhao.packs.elixir_resolve import (
    LOCAL_HOP,
    _DEF_KEYWORDS,
    _Result,
    _dotfree,
    clause_body_range,
    directive_module,
    do_block,
    first_argument,
    module_name_of,
    text,
)

CALLBACK_MODULES = frozenset({
    "Plug.Builder", "Plug.Router", "Phoenix.Controller", "Phoenix.Endpoint",
    "Phoenix.Router",
})
ROUTER_MODULES = frozenset({"Plug.Router", "Phoenix.Router"})
ROUTE_VERBS = frozenset({
    "get", "post", "put", "patch", "delete", "head", "options", "match",
})


@dataclass
class _Acc:
    refs: list[ExtractedRef] = field(default_factory=list)
    sites: list[tuple[int, int, ExtractedImport]] = field(default_factory=list)
    routes: list[ExtractedSymbol] = field(default_factory=list)
    route_spans: list[tuple[int, int, str, str]] = field(default_factory=list)


def _call_kw(node: Node) -> str | None:
    """Identifier target of a call (``plug`` in ``plug(:x)``), else None."""
    if node.type != "call":
        return None
    target = node.child_by_field_name("target")
    return text(target) if target is not None and target.type == "identifier" else None


def _uses_module(db: Node, modules: frozenset[str]) -> bool:
    return any(
        _call_kw(ch) == "use" and directive_module(ch) in modules for ch in db.children
    )


def _local_ref(acc: _Acc, np: str, node: Node, module_np: str) -> None:
    """A same-module reference to ``np`` through the local-hop site."""
    target = _dotfree(np)
    acc.refs.append(ExtractedRef(target, "call", node.start_byte, node.end_byte, module_np))
    acc.sites.append((node.start_byte, node.end_byte,
                      ExtractedImport(module_np, [target], [LOCAL_HOP + np], None)))


def _route_name(call: Node) -> str:
    verb = (_call_kw(call) or "").upper()
    arg = first_argument(call)
    if arg is None:
        path = ""
    elif arg.type == "string":
        content = next((c for c in arg.children if c.type == "quoted_content"), None)
        path = text(content) if content is not None else ""
    else:
        path = text(arg)
    return f"route {verb} {path.replace('/', '%2F')}"


def _plug_atom_name(arg: Node) -> str | None:
    """The callback name a static atom argument names, else None.

    ``:name`` is a plain atom; ``:"name"`` is a quoted_atom. Only a quoted atom
    with ONE quoted_content child and no interpolation/escape is evaluated
    here — anything dynamic stays unrecognized (zero-FP).
    """
    if arg.type == "atom":
        written = text(arg)
        return None if written.startswith(':"') else written[1:]
    if arg.type == "quoted_atom":
        content = [c for c in arg.children if c.type == "quoted_content"]
        dynamic = any(c.type in ("interpolation", "escape_sequence") for c in arg.children)
        return text(content[0]) if len(content) == 1 and not dynamic else None
    return None


def _module_body(full: str, db: Node, acc: _Acc) -> None:
    """Module-level statements of one defmodule body."""
    callbacks = _uses_module(db, CALLBACK_MODULES)
    routes = _uses_module(db, ROUTER_MODULES)
    for ch in db.children:
        kw = _call_kw(ch)
        if callbacks and kw == "plug":
            arg = first_argument(ch)
            name = _plug_atom_name(arg) if arg is not None else None
            if name is not None:
                _local_ref(acc, f"{full}/{name}/2", arg, full)
        elif routes and kw in ROUTE_VERBS:
            body_start, body_end, body_status = clause_body_range(ch)
            if do_block(ch) is None and body_status != BODY_OK:
                continue  # options without a do body: not a routable symbol
            np = f"{full}/{_route_name(ch)}"
            acc.routes.append(ExtractedSymbol(
                np, "route", ch.start_byte, ch.end_byte, body_start, body_end, body_status,
            ))
            acc.route_spans.append((ch.start_byte, ch.end_byte, np, full))


def _modules(node: Node, parent: str | None):
    """(full module name, do_block) for every named defmodule in the tree."""
    for ch in node.children:
        if _call_kw(ch) == "defmodule":
            name = module_name_of(ch)
            full = (f"{parent}.{name}" if parent else name) if name else parent
            db = do_block(ch)
            if name is not None and db is not None:
                yield full, db
            yield from _modules(ch, full)
        else:
            yield from _modules(ch, parent)


def plug_pass(root: Node, out: _Result) -> None:
    """Add plug callback refs and router route symbols to ``out``."""
    acc = _Acc()
    for full, db in _modules(root, None):
        _module_body(full, db, acc)
    if not (acc.refs or acc.routes):
        return

    route_calls = {(s, e) for s, e, _np, _full in acc.route_spans}

    def inside_route(start: int, end: int) -> tuple[str, str] | None:
        for s, e, np, full in acc.route_spans:
            if s < start and end <= e:
                return np, full
        return None

    # The route macro's own bare-call ref/site is not a use of get/match/...
    refs = []
    for r in out.refs:
        if (r.start_byte, r.end_byte) in route_calls:
            continue
        owner = inside_route(r.start_byte, r.end_byte)
        # Only refs the structural walk put on the enclosing MODULE move to the
        # route; a nested symbol's refs keep their owner.
        if owner is not None and r.in_symbol == owner[1]:
            refs.append(ExtractedRef(
                r.target_name, r.kind, r.start_byte, r.end_byte, owner[0],
            ))
        else:
            refs.append(r)
    sites = [s for s in out.sites if (s[0], s[1]) not in route_calls]
    out.refs = refs + acc.refs
    out.sites = sorted(sites + acc.sites, key=lambda s: s[0])
    out.symbols = sorted(out.symbols + acc.routes, key=lambda s: s.start_byte)