"""Elixir pack resolution impl + shared tree helpers (bug f6fc93e).

Everything here is pure over the tree/path inputs. Grammar facts were probed
against tree-sitter-elixir 0.3.5: ``call`` nodes carry a ``target`` field
(identifier or ``dot``) with ``arguments`` / ``do_block`` as UNNAMED
children; ``dot`` has ``left``/``operator``/``right`` fields (an anonymous
``f.(x)`` call has no ``right``); default parameters are ``binary_operator``
nodes with operator ``\\````\\``; module attributes are ``unary_operator``
``@`` nodes whose operand is a ``call`` (write) or bare ``identifier``
(read); captures are ``unary_operator`` ``&`` wrapping a ``binary_operator``
``/``.

Conventions (docs/specs/elixir-pack.md §2): the dotted module is ONE
name_path segment (``MiraiRedux.Tools``), functions are ``Mod/name/arity``,
qualified call refs are stored dot-free as ``qualifier__name/arity`` (Go
pack precedent) so the FROZEN language-neutral rule engine
(resolve._resolve_core) resolves them through per-call virtual import
sites; a trailing all-digit name_path segment is an arity, never an
identifier (identifiers cannot be all digits).
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from dataclasses import dataclass

from tree_sitter import Node

from zhao.packs import BODY_EMPTY, BODY_OK, ExtractedSymbol

# do-block children that are not statements: keywords, comments and ``;``.
_NON_STATEMENT = ("do", "end", "comment", ";")
_DEF_KEYWORDS = ("def", "defp", "defmacro", "defmacrop", "defdelegate")
_KINDS = {
    "def": "function",
    "defdelegate": "function",
    "defp": "functionp",
    "defmacro": "macro",
    "defmacrop": "macrop",
}
_DIRECTIVES = ("alias", "use", "require", "import")
_ARG_PUNCT = ("(", ")", ",")
_METADATA_ATTRS = frozenset({
    "doc", "moduledoc", "typedoc", "spec", "type", "typep", "opaque",
    "behaviour", "callback", "macrocallback", "impl", "compile", "derive",
    "enforce_keys", "before_compile", "after_compile", "after_verify",
    "on_load", "external_resource", "dialyzer", "vsn",
})
_DEFAULT_OP = b"\\" + b"\\"
# Virtual-import source_name marker for same-module BARE-call hops: lets
# target_ids apply defp visibility correctly (a qualified hop can never
# reach a defp; a bare hop is the module's own call and may).
LOCAL_HOP = "local:"


# --- probed tree-sitter helpers ---------------------------------------------


def text(node: Node) -> str:
    return node.text.decode("utf-8", "replace")


def arguments(node: Node) -> Node | None:
    """The ``arguments`` child of a call (an unnamed child, not a field)."""
    return next((c for c in node.children if c.type == "arguments"), None)


def do_block(node: Node) -> Node | None:
    return next((c for c in node.children if c.type == "do_block"), None)


def first_argument(node: Node) -> Node | None:
    args = arguments(node)
    if args is None:
        return None
    return next((c for c in args.children if c.type not in _ARG_PUNCT), None)


def call_arity(call: Node) -> int:
    """Explicit arity: top-level argument children (a trailing keyword list
    is ONE argument, a ``\\\\`` default parameter is ONE parameter) plus one
    when the call carries a do-block (``do ... end`` sugars a trailing
    ``do:`` keyword). Pipe injection is handled by the caller."""
    args = arguments(call)
    n = len([c for c in args.children if c.type not in _ARG_PUNCT]) if args else 0
    if do_block(call) is not None:
        n += 1
    return n


def is_field_read(dot_call: Node) -> bool:
    """A dot-target call with NO argument list and no do block on a receiver
    that is not an alias/atom is a map/struct READ, not dispatch: `var.field`,
    `&N.field`, `@attr.field`, `f(x).field` (bugs 557e08d, 6b773e7). A bare
    `Mod.fun` / `:mod.fun` on the left stays a zero-arity remote call.
    """
    if arguments(dot_call) is not None or do_block(dot_call) is not None:
        return False
    tgt = dot_call.child_by_field_name("target")
    left = tgt.child_by_field_name("left") if tgt is not None else None
    return left is not None and left.type not in ("alias", "atom")


def head_of(def_call: Node):
    """(name node, head call | None, arity) of a def-family call.

    Handles bare heads (``def a, do: 1``), parenthesized heads and ``when``
    guards (possibly multi-line: the guard is a binary_operator wrapping the
    head call on the left)."""
    head = first_argument(def_call)
    if head is not None and head.type == "binary_operator":
        op = head.child_by_field_name("operator")
        left = head.child_by_field_name("left")
        if op is not None and text(op) == "when" and left is not None:
            head = left
    if head is None:
        return None, None, 0
    if head.type == "call":
        tgt = head.child_by_field_name("target")
        if tgt is not None and tgt.type == "identifier":
            return tgt, head, call_arity(head)
        return None, None, 0
    if head.type == "identifier":
        return head, None, 0
    return None, None, 0


def clause_body_range(def_call: Node) -> tuple[int, int, str]:
    """One clause's body as (start, end, body_status). Offsets are always real:
    the first..last statement of a do-block, or the ``do:`` pair VALUE of a
    one-liner clause. Comments and ``;`` separators outside the statements stay
    outside the range. An empty do-block gets a zero-width range right after
    its ``do`` keyword, status BODY_EMPTY; so does a clause with no body."""
    db = do_block(def_call)
    if db is not None:
        stmts = [c for c in db.children if c.type not in _NON_STATEMENT]
        if stmts:
            return stmts[0].start_byte, stmts[-1].end_byte, BODY_OK
        do_kw = next((c for c in db.children if c.type == "do"), None)
        at = do_kw.end_byte if do_kw is not None else db.start_byte
        return at, at, BODY_EMPTY
    args = arguments(def_call)
    if args is not None:
        for ch in args.children:
            if ch.type != "keywords":
                continue
            for pair in ch.children:
                key = pair.child_by_field_name("key")
                value = pair.child_by_field_name("value")
                if (key is not None and value is not None
                        and text(key).rstrip().rstrip(":") == "do"):
                    return value.start_byte, value.end_byte, BODY_OK
    return def_call.end_byte, def_call.end_byte, BODY_EMPTY


def module_body_range(defmodule_call: Node) -> tuple[int, int]:
    db = do_block(defmodule_call)
    if db is not None and len(db.children) >= 2:
        return db.children[0].end_byte, db.children[-1].start_byte
    args = arguments(defmodule_call)
    if args is not None:
        for ch in args.children:
            if ch.type == "keywords":
                for pair in ch.children:
                    if pair.type == "pair" and pair.children:
                        return pair.children[-1].start_byte, pair.children[-1].end_byte
    return defmodule_call.start_byte, defmodule_call.end_byte


def default_positions(head_call: Node | None) -> frozenset[int]:
    """1-based parameter positions that carry ``\\\\`` defaults."""
    if head_call is None:
        return frozenset()
    args = arguments(head_call)
    if args is None:
        return frozenset()
    out: set[int] = set()
    i = 0
    for ch in args.children:
        if ch.type in _ARG_PUNCT:
            continue
        i += 1
        if ch.type == "binary_operator":
            op = ch.child_by_field_name("operator")
            if op is not None and op.text == _DEFAULT_OP:
                out.add(i)
    return frozenset(out)


def param_names(head_call: Node | None) -> frozenset[str]:
    """Plain names bound by a clause head (params + default-left names)."""
    if head_call is None or head_call.type != "call":
        return frozenset()
    args = arguments(head_call)
    if args is None:
        return frozenset()
    out: set[str] = set()
    for ch in args.children:
        if ch.type in _ARG_PUNCT:
            continue
        if ch.type == "identifier":
            out.add(text(ch))
        elif ch.type == "binary_operator":
            left = ch.child_by_field_name("left")
            op = ch.child_by_field_name("operator")
            if (
                left is not None
                and left.type == "identifier"
                and op is not None
                and op.text == _DEFAULT_OP
            ):
                out.add(text(left))
    return frozenset(out)


def alias_bindings(alias_call: Node) -> list[tuple[str, str]]:
    """(bound short name, full module) pairs of an ``alias`` directive.

    ``alias A.B`` binds B -> A.B; grouped ``alias P.{A, B}`` and nested
    ``alias P.Q.{A, B}`` bind each member against the written prefix."""
    first = first_argument(alias_call)
    if first is None:
        return []
    if first.type == "alias":
        mod = text(first)
        return [(mod.rsplit(".", 1)[-1], mod)]
    if first.type == "dot":
        left = first.child_by_field_name("left")
        right = first.child_by_field_name("right")
        if left is None or right is None or left.type != "alias" or right.type != "tuple":
            return []
        prefix = text(left)
        out: list[tuple[str, str]] = []
        for member in right.children:
            if member.type == "alias":
                mod = text(member)
                out.append((mod.rsplit(".", 1)[-1], f"{prefix}.{mod}"))
        return out
    return []


def directive_module(node: Node) -> str | None:
    """The referenced module of use/require/import/@behaviour."""
    first = first_argument(node)
    if first is not None and first.type in ("alias", "atom"):
        return text(first)
    return None


def module_name_of(defmodule_call: Node) -> str | None:
    first = first_argument(defmodule_call)
    if first is not None and first.type in ("alias", "atom"):
        return text(first)
    return None


def qualified_target(qualifier: str, fname: str, arity: int) -> str:
    """Dot-free encoding of a qualified call target (Go pack precedent):
    ``MiraiRedux.Tools.dispatch/3`` -> ``MiraiRedux__Tools__dispatch/3``.

    The ``__`` join never collides with a symbol name_path's last segment
    (function/arity segments start lowercase; modules and ``@attr`` have no
    ``__``-joined arity suffix), so rule 1 cannot mis-bind it and rule 1's
    import-conflict check never fires on it."""
    return qualifier.replace(".", "__") + "__" + f"{fname}/{arity}"


def _dotfree(np: str) -> str:
    """Dot-free form of a module-qualified name_path (identity for
    single-segment modules). The frozen core refuses any ref target
    containing ``.``; the local-hop site carries the REAL np in
    source_names so target_ids' plain_ids lookup stays exact."""
    return np.replace(".", "__")


def resolve_qualifier(qual: str, aliases: dict[str, str],
                      ambiguous: set[str]) -> str | None:
    """The module a written alias qualifier stands for, or None to refuse:
    a dotted qualifier is absolute; an ambiguous binding (two modules in
    this module) refuses; an unbound single segment is a top-level module."""
    if "." in qual:
        return qual
    if qual in ambiguous:
        return None
    return aliases.get(qual, qual)


def find_at(root: Node, start_byte: int) -> Node | None:
    """Outermost NON-ROOT node starting exactly at ``start_byte`` (pre-order).

    The ``source`` root starts at byte 0, so self-matching returned the file
    itself for the first top-level declaration — a defmodule at offset 0 was
    shadowed, definition_name_range came back None, and the rename-site
    fallback spliced over the ``def`` keyword (bug 0032af8). The walk starts
    at the root's children; a child starting past the target cannot contain
    it, so it and the rest are skipped."""
    for ch in root.children:
        if ch.start_byte == start_byte:
            return ch
        if ch.start_byte < start_byte:
            got = find_at(ch, start_byte)
            if got is not None:
                return got
    return None


def definition_name_range(root: Node, start_byte: int) -> tuple[int, int] | None:
    """Byte range of a definition's NAME for rename (spec §8).

    def-family: the head's name identifier; defmodule: the module alias /
    atom argument; ``@attr``: from the ``@`` through the name identifier."""
    node = find_at(root, start_byte)
    if node is None:
        return None
    if node.type == "call":
        tgt = node.child_by_field_name("target")
        if tgt is not None and tgt.type == "identifier":
            kw = text(tgt)
            if kw == "defmodule":
                first = first_argument(node)
                if first is not None:
                    return first.start_byte, first.end_byte
                return None
            if kw in _DEF_KEYWORDS:
                name_node, _head, _arity = head_of(node)
                if name_node is not None:
                    return name_node.start_byte, name_node.end_byte
                return None
        return None
    if node.type == "unary_operator":
        op = node.child_by_field_name("operator")
        operand = node.child_by_field_name("operand")
        if op is not None and text(op) == "@" and operand is not None:
            if operand.type == "identifier":  # read form has no name range
                return None
            if operand.type == "call":
                name_node = operand.child_by_field_name("target")
                if name_node is not None and name_node.type == "identifier":
                    return node.start_byte, name_node.end_byte
        return None
    return None


# --- module candidates (spec §5) ---------------------------------------------

_SNAKE_1 = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SNAKE_2 = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")


def snake(segment: str) -> str:
    """CamelCase -> snake_case (Elixir Macro.underscore approximation)."""
    out = _SNAKE_1.sub("_", segment)
    out = _SNAKE_2.sub("_", out)
    return out.lower()


def module_candidates(file: str, module: str) -> list[str]:
    """Conservative dotted-module -> repo-file candidates (spec §5).

    No mix project knowledge: for ``A.B.C`` the snake_case tails ``a/b/c``,
    ``b/c``, ``c`` (leading-drop suffixes) with BOTH ``.ex`` and ``.exs``
    (bug 9fae8d0: tests live in .exs) under every ancestor directory of
    the importing file plus the ``lib/`` and ``test/support/`` bases.
    Erlang atom modules (``:m``) never map; this list is only the FALLBACK
    (bug 9fae8d0: the core consults the indexed defmodules first) and its
    exactly-one-present selection refuses ambiguity (I2); the name_path
    match in target_ids keeps single-segment probing FP-free."""
    if not module or module.startswith(":"):
        return []
    segs = module.split(".")
    if not all(segs):
        return []
    parts = [snake(s) for s in segs]
    tails = ["/".join(parts[k:]) for k in range(len(parts))]
    bases: list[str] = []
    d = posixpath.dirname(file)
    while d:
        bases.append(d)
        d = posixpath.dirname(d)
    bases += ["", "lib", "test/support"]
    cands = [f"{b}/{t}{ext}" if b else f"{t}{ext}"
             for b in bases for t in tails for ext in (".ex", ".exs")]
    return list(dict.fromkeys(cands))


def target_ids(f: str, n: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
    """Symbol ids an Elixir import hop of ``n`` (a full name_path carrying
    the CALL's arity) binds in target file ``f`` (spec §5).

    (a) module-private targets (defp/defmacrop) are refused — a qualified
    call can never reach one (verified against Elixir 1.20, even
    same-module); (b) default-arity matching: arity k resolves to the
    declared ``name/N`` (N > k) only when every position k+1..N defaults —
    ambiguous N candidates refuse; (c) exact ``plain_ids`` lookup."""
    if not n:
        return []
    local = n.startswith(LOCAL_HOP)
    if local:
        n = n[len(LOCAL_HOP):]
    analysis = analysis_for(f) if analysis_for is not None else None
    bindings = getattr(analysis, "bindings", None) if analysis is not None else None
    if not local and bindings is not None and n in getattr(bindings, "private", frozenset()):
        # a QUALIFIED hop can never reach a defp/defmacrop (verified against
        # Elixir 1.20, even same-module); bare local hops may (same module)
        return []
    exact = plain_ids(f, n) if plain_ids is not None else []
    if exact:
        return exact
    if "/" not in n:
        return []
    base, _, kseg = n.rpartition("/")
    if not kseg.isdigit():
        return []
    k = int(kseg)
    funcs = getattr(bindings, "funcs", {}) if bindings is not None else {}
    table = funcs.get(base, {})
    candidates = [
        arity
        for arity, defaults in table.items()
        if arity > k and all(p in defaults for p in range(k + 1, arity + 1))
    ]
    if len(candidates) != 1:
        return []
    return plain_ids(f, f"{base}/{candidates[0]}")


# --- rule-0 duck-typed bindings (spec §5) ------------------------------------


@dataclass(frozen=True)
class FunctionScope:
    start_byte: int
    end_byte: int
    names: frozenset[str]
    has_star: bool = False


@dataclass(frozen=True)
class ClassScope:
    start_byte: int
    end_byte: int
    name_path: str
    names: frozenset[str]


@dataclass(frozen=True)
class Bindings:
    """Duck-typed on module_defs/module_other/functions/classes (the frozen
    core's rule 0a/0b/0c). Elixir ref targets are arity- or ``__``-encoded,
    so those rules are documented no-ops; the module-body pseudo-scopes in
    ``functions`` scope virtual import sites module-locally, ``private``
    feeds the import-hop privacy refusal, ``funcs`` (base name_path ->
    arity -> default positions) feeds default-arity matching, and
    module_defs/module_other carry the plain module-scope names the rename
    collision check needs."""

    module_defs: dict[str, int]
    module_other: dict[str, int]
    functions: tuple[FunctionScope, ...]
    classes: tuple[ClassScope, ...] = ()
    private: frozenset[str] = frozenset()
    funcs: dict[str, dict[int, frozenset[int]]] = None  # set by the pack


def empty_counters() -> tuple[Counter, Counter]:
    return Counter(), Counter()


class _Sym:
    __slots__ = ("name_path", "kind", "start", "end", "body_start", "body_end",
                 "body_status")

    def __init__(self, name_path, kind, start, end, body_start, body_end,
                 body_status=BODY_OK):
        self.name_path = name_path
        self.kind = kind
        self.start = start
        self.end = end
        self.body_start = body_start
        self.body_end = body_end
        self.body_status = body_status

    def frozen(self) -> ExtractedSymbol:
        return ExtractedSymbol(
            name_path=self.name_path,
            kind=self.kind,
            start_byte=self.start,
            end_byte=self.end,
            body_start=self.body_start,
            body_end=self.body_end,
            body_status=self.body_status,
        )


class _Result:
    __slots__ = ("symbols", "refs", "imports", "sites", "bindings")
