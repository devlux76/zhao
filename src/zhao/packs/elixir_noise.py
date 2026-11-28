"""Diagnostics noise budget for the Elixir pack (bug 5f38e6d, issue #22).

Elixir dispatches a receiver-less call to a local def first, then to the
names every module implicitly imports from ``Kernel`` and
``Kernel.SpecialForms``. Only the local case can name a repo symbol: a bare
call to an auto-imported name (``if``, ``case``, ``with``, ``try``,
``to_string``, ``is_nil``, ``elem``, ``inspect``, ``is_binary``,
``defstruct``, …) that the enclosing module does NOT define can never
resolve, and emitting it as a module-qualified call ref made ~70% of the
dogfood corpus' unresolved list noise. Remote calls into stdlib / common hex
deps / Erlang atoms (``Enum.map/2``, ``Jason.decode!/1``,
``:gen_statem.call/2``) are the same class: no repo file behind them.

The contract (docs/specs/elixir-pack.md §3.6–3.7):

- ``zhao.packs.elixir._walk`` records module-qualified bare-call refs of
  auto-imported names in a deferred list; ``drop_autoimport_noise`` runs once
  the walk finishes (defs may follow their callers, so the module's defined
  set is only complete then) and removes ref+site pairs the module never
  defines. A local shadow keeps its resolvable ref — zero-FP.
- remote calls whose resolved module is external carry kind
  ``zhao.packs.EXTERNAL_REF_KIND`` instead of ``"call"``: still
  resolution-attempted (a repo that maps the module resolves), but an
  unresolved external is counted in the ``external`` bucket, never
  ``unresolved`` (``read.status``, ``read.diagnostics``, index reports).
- ``display_target_name`` renders the stored dot-free target in name_path
  format for the diagnostics surface; storage stays dot-free because the
  frozen core refuses dotted targets (resolve.py ``.`` pre-check).
"""

from __future__ import annotations

# Mirrors elixir_modrefs.MODULE_REF (that module imports this one, so the
# constant is repeated rather than imported): module-ref targets are the
# prefix plus the dot-free module name_path.
MODULE_REF_PREFIX = "mod:"

# Names Elixir auto-imports into EVERY module (Kernel + Kernel.SpecialForms
# + the def-macros), restricted to those the grammar can present as an
# identifier call target. Operators arrive as binary/unary nodes (never
# ``call``), so listing them here would be inert; entries are the callable
# bare spellings instead.
KERNEL_AUTOIMPORTS = frozenset({
    # special forms
    "apply", "case", "cond", "for", "fn", "quote", "receive", "super",
    "try", "unquote", "unquote_splicing", "when", "with",
    # Kernel macros
    "and", "or", "not", "in", "if", "unless", "raise", "reraise", "throw",
    "struct", "struct!", "match?", "get_in", "put_in", "update_in",
    "get_and_update_in", "pop_in", "send", "exit", "spawn", "spawn_link",
    "spawn_monitor", "destructure", "bool", "warn_if",
    # def-macros (defmodule/def/defp/defmacro/defmacrop are handled by the
    # walk as definitions; the rest arrive as bare calls)
    "defdelegate", "defguard", "defguardp", "defmacrocallback",
    "defcallback", "defoverridable", "defimpl", "defprotocol",
    "defexception", "defstruct", "deftransform", "deftransformp",
    # Kernel functions (guards, conversions, tuples, arithmetic)
    "abs", "binary_part", "bit_size", "byte_size", "ceil", "div", "elem",
    "float", "function_exported?", "hd", "inspect", "integer", "is_atom",
    "is_binary", "is_bitstring", "is_boolean", "is_exception", "is_float",
    "is_function", "is_integer", "is_list", "is_map", "is_map_key",
    "is_nil", "is_number", "is_pid", "is_port", "is_reference", "is_struct",
    "is_tuple", "length", "macro_exported?", "make_ref", "map_size", "max",
    "min", "node", "rem", "round", "self", "tl", "to_charlist", "to_string",
    "trunc", "tuple_size", "tap", "then",
})

# Top-level Elixir stdlib modules, tooling modules, and common hex deps:
# remote calls whose RESOLVED module's top segment is here are external to
# any indexed app repo. Classification only affects the unresolved-vs-
# external counting bucket, never the stored resolution attempt (a repo that
# genuinely defines one of these modules still resolves its calls).
ELIXIR_EXTERNAL_MODULES = frozenset({
    # Elixir stdlib
    "Access", "Agent", "Application", "ArgumentError", "ArithmeticError",
    "Atom", "BadArityError", "BadBooleanError", "BadFunctionError",
    "BadMapError", "BadStructError", "Base", "Behaviour", "Bitwise",
    "Calendar", "CaseClauseError", "Code", "Collectable", "CompileError",
    "CondClauseError", "Config", "Date", "DateTime", "Dict",
    "DynamicSupervisor", "Enum", "Enumerable", "ErlangError", "Exception",
    "File", "Float", "Function", "FunctionClauseError", "GenServer",
    "HashDict", "HashSet", "IO", "Inspect", "Integer", "Kernel", "Keyword",
    "List", "Macro", "Map", "MapSet", "MatchError", "Module",
    "NaiveDateTime", "Node", "OptionParser", "Path", "Port", "Process",
    "Protocol", "Range", "Record", "Regex", "Registry", "RuntimeError",
    "Set", "Stream", "String", "StringIO", "Supervisor", "System",
    "SystemLimitError", "Task", "Time", "TokenMissingError",
    "TryClauseError", "Tuple", "URI", "UndefinedFunctionError",
    "UnicodeConversionError", "Version", "WithClauseError",
    # Elixir tooling
    "ExUnit", "Logger", "Mix",
    # common hex deps
    "Absinthe", "Bypass", "Credo", "Decimal", "Dialyxir", "Ecto", "Finch",
    "Gettext", "Guardian", "HTTPoison", "Jason", "Joken", "Mox",
    "NimbleOptions", "Oban", "Phoenix", "Plug", "Pow", "Req", "Swoosh",
    "Telemetry", "Tesla", "Timex",
})


def is_external_module(module: str) -> bool:
    """Whether a resolved module qualifier names an external module:
    ``:atom``-qualified targets are always external (Erlang modules never map
    to ``.ex`` files); dotted modules classify by their TOP segment
    (``Ecto.Query`` -> ``Ecto``)."""
    if not module:
        return False
    if module.startswith(":"):
        return True
    top, _, _ = module.partition(".")
    return top in ELIXIR_EXTERNAL_MODULES


def drop_autoimport_noise(refs, sites, deferred, funcs_table) -> None:
    """Remove the deferred bare-call refs (and their ``local:`` virtual
    import sites) whose enclosing module never defines the plain name
    (bug 5f38e6d). ``deferred`` entries are ``(refs_idx, sites_idx, base)``
    with ``base`` a ``funcs_table`` key (``"Mod/name"``, dotted module form);
    runs after the full walk so a def below the call still counts as a local
    shadow (kept, resolvable)."""
    drop_refs: set[int] = set()
    drop_sites: set[int] = set()
    for ridx, sidx, base in deferred:
        if base not in funcs_table:
            drop_refs.add(ridx)
            if sidx is not None:
                drop_sites.add(sidx)
    if drop_refs:
        refs[:] = [r for i, r in enumerate(refs) if i not in drop_refs]
    if drop_sites:
        sites[:] = [s for i, s in enumerate(sites) if i not in drop_sites]


def display_target_name(target_name: str) -> str:
    """Name_path-format display of a stored dot-free Elixir ref target (bug
    5f38e6d). The dot-free encoding (``__`` for a module's ``.``) exists only
    because the frozen core refuses dotted targets; diagnostics print the
    name_path form instead:

    ``Ledger__FollowThrough__sweep/2`` -> ``Ledger.FollowThrough/sweep/2``
    (qualified) and ``Ledger__FollowThrough/sheelf/1`` ->
    ``Ledger.FollowThrough/sheelf/1`` (bare-call form, module dots encoded).

    Heuristic and display-only: ``__MODULE__`` and targets with no
    ``__``-joined module segment are returned untouched."""
    tn = target_name
    if tn.startswith(MODULE_REF_PREFIX):  # module ref target (§6, #2504510)
        mod = tn[len(MODULE_REF_PREFIX):]
        return mod.replace("__", ".") if mod else tn
    if tn == "__MODULE__" or "__" not in tn or "/" not in tn:
        return tn
    base, _, ar = tn.rpartition("/")
    if not ar.isdigit():
        return tn
    if "/" in base:  # bare-call form: <module dots-as-__>/<name>/<arity>
        mod, _, fname = base.rpartition("/")
        if "__" in mod:
            return f"{mod.replace('__', '.')}/{fname}/{ar}"
        return tn
    mod, _, fname = base.rpartition("__")
    if not mod or not fname:
        return tn
    return f"{mod.replace('__', '.')}/{fname}/{ar}"
