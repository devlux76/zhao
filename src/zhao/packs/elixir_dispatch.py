"""GenServer / :gen_statem behaviour callback dispatch synthesis (bug 7c53251).

Elixir servers are called through the GenServer / GenStateMachine runtimes:
``GenServer.call(server, req)`` contains no textual reference to the module
that will answer it, so plain static extraction gives every ``handle_call/3``
an empty caller layer (the bug). This module turns the syntactically visible
parts of such a call into a synthetic call ref on the callback the runtime
will dispatch to, mirroring the bare-call convention: dot-free target plus a
``local:`` virtual import site resolved through rule 2 (elixir.py header).

Soundness rules (docs/specs/elixir-pack.md §12) — every synthetic ref names a
callback that EXISTS in the enclosing module (the walk's function table is
complete before emission), and:

- the family comes from the written qualifier, alias-expanded: GenServer /
  :gen_server dispatch server events, GenStateMachine / :gen_statem state
  events;
- receiver classification: ``__MODULE__`` or an alias expanding to the
  enclosing module PROVES self-dispatch; variables, calls and (via/global)
  tuples are opaque and synthesize only under the module's own
  ``use``/``@behaviour`` marker (the API-module convention of calling one's
  own server); atoms and syntactically FOREIGN receiver modules
  (``GenServer.call(Store, x)`` from another module) are refused — the
  normal qualified ref stays unresolved and honest, no fabricated
  cross-file edges;
- start-family forms read the server MODULE argument (GenServer position 0,
  gen_statem name-first forms positions 0/1), self-proof only:
  ``GenServer.start_link(x, ...)`` with a variable module stays unsynthesized;
- ``handle_info/2`` gets no synthetic callers: senders address pids
  (``send(pid, msg)``), never a statically named module (honest empty).
"""

from tree_sitter import Node

from zhao.packs import ExtractedImport, ExtractedRef
from zhao.packs.elixir_resolve import (
    LOCAL_HOP,
    _ARG_PUNCT,
    _dotfree,
    arguments,
    first_argument,
    resolve_qualifier,
    text,
)

# written (alias-expanded) qualifier -> behaviour family
FAMILIES = {
    "GenServer": "server",
    ":gen_server": "server",
    "GenStateMachine": "statem",
    ":gen_statem": "statem",
}

# fname -> callbacks the runtime dispatches to; gen_statem events hit
# handle_event/4 under :handle_event_function or the dedicated handle_event_*
# shortcuts under state_functions — both targets are emitted when defined.
_CALLBACKS = {
    "server": {
        "call": ("handle_call/3",),
        "cast": ("handle_cast/2",),
        "stop": ("terminate/2",),
        "start": ("init/1",),
        "start_link": ("init/1",),
    },
    "statem": {
        "call": ("handle_event/4", "handle_event_call/5"),
        "cast": ("handle_event/4", "handle_event_cast/3"),
        "stop": ("terminate/3",),
        "start": ("init/1",),
        "start_link": ("init/1",),
        "start_spawn": ("init/1",),
    },
}
# these forms take the server (pid/name/module) as the call's first argument;
# the remaining ones (start family) take the server MODULE instead
_SERVER_FORM = frozenset({"call", "cast", "stop"})
# start-family module-argument positions per family (gen_statem name-first)
_MODULE_FORM = {"server": (0,), "statem": (0, 1)}


class DispatchSynth:
    """Per-walk state: behaviour markers (module_np -> families) and recorded
    dispatch sites, consumed by emit() after the walk (markers and the
    function table are only complete then)."""

    def __init__(self) -> None:
        self.marked: dict[str, set[str]] = {}
        self.sites: list[tuple] = []

    def directive(
        self,
        kw: str,
        mod: str | None,
        module_np: str | None,
        aliases: dict[str, str],
        ambiguous: set[str],
    ) -> None:
        """`use GenServer` / `@behaviour :gen_statem` mark the module as
        answering that API's callbacks (`require`/`import` never do)."""
        if mod is None or module_np is None:
            return
        if kw != "use" and kw != "behaviour":
            return
        fam = FAMILIES.get(resolve_qualifier(mod, aliases, ambiguous))
        if fam is not None:
            self.marked.setdefault(module_np, set()).add(fam)

    def call(
        self,
        node: Node,
        fname: str,
        mod: str,
        module_np: str | None,
        enc: str | None,
        aliases: dict[str, str],
        ambiguous: set[str],
        piped: bool,
    ) -> None:
        """Classify one qualified GenServer/GenStateMachine call site during
        the walk (elixir.py visit_qualified); emission waits for emit()."""
        fam = FAMILIES.get(mod)
        if fam is None or module_np is None:
            return
        cbs = _CALLBACKS[fam].get(fname)
        if cbs is None:
            return
        if fname in _SERVER_FORM:
            # the pipe injects the piped value as the server arg: opaque
            kind = ("opaque" if piped
                    else self._receiver_class(
                        first_argument(node), module_np, aliases, ambiguous))
            if kind == "refuse":
                return
        elif self._module_arg_self(node, fam, module_np, aliases, ambiguous):
            kind = "self"
        else:
            return
        self.sites.append((module_np, enc, node.start_byte, node.end_byte,
                           fam, cbs, kind))

    def emit(self, defined: set[str], refs: list, sites: list) -> None:
        """Append the synthetic dispatch refs + local-hop sites: a self-proven
        receiver qualifies directly; an opaque receiver needs the module's
        behaviour marker; the target callback must exist in ``defined`` (no
        unresolved-ref noise)."""
        seen: set[tuple[str, int]] = set()
        for module_np, enc, sb, eb, fam, cbs, kind in self.sites:
            if kind == "opaque" and fam not in self.marked.get(module_np, ()):
                continue
            for cb in cbs:
                np = f"{module_np}/{cb}"
                if np not in defined or (np, sb) in seen:
                    continue
                seen.add((np, sb))
                target = _dotfree(np)
                refs.append(ExtractedRef(target, "call", sb, eb, enc))
                sites.append((sb, eb, ExtractedImport(
                    module_np, [target], [LOCAL_HOP + np], None)))

    @staticmethod
    def _receiver_class(
        arg: Node | None,
        module_np: str,
        aliases: dict[str, str],
        ambiguous: set[str],
    ) -> str:
        """"self" | "opaque" | "refuse": __MODULE__ / own alias prove
        self-dispatch; variables, calls and via/global tuples are opaque;
        atoms name registered processes of unknown module and foreign module
        aliases name a DIFFERENT server — both refused (no cross-file
        attribution without the target's own markers)."""
        if arg is None:
            return "refuse"
        if arg.type == "identifier":
            return "self" if text(arg) == "__MODULE__" else "opaque"
        if arg.type == "alias":
            mod = resolve_qualifier(text(arg), aliases, ambiguous)
            if mod is None:
                return "refuse"  # ambiguous binding
            return "self" if mod == module_np else "refuse"
        if arg.type in ("call", "tuple"):
            return "opaque"
        return "refuse"

    @staticmethod
    def _module_arg_self(
        node: Node,
        fam: str,
        module_np: str,
        aliases: dict[str, str],
        ambiguous: set[str],
    ) -> bool:
        """A start-family call passes the enclosing MODULE in one of the
        API's module-argument positions."""
        args = arguments(node)
        kids = (
            [c for c in args.children if c.type not in _ARG_PUNCT]
            if args is not None
            else []
        )
        for i in _MODULE_FORM[fam]:
            if i >= len(kids):
                continue
            a = kids[i]
            if a.type == "identifier" and text(a) == "__MODULE__":
                return True
            if a.type == "alias" and resolve_qualifier(
                text(a), aliases, ambiguous
            ) == module_np:
                return True
        return False
