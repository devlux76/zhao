"""ExUnit test blocks as symbols and owners of their body refs (issue #43).

A module that explicitly ``use``s ``ExUnit.Case`` compiles each
``test "name" do ... end`` into a generated ``test name`` function, but the
structural walk attributes the block's refs to the enclosing module. That
made ``impact`` unable to tell WHICH test exercises a function. This pass
runs after the structural walk, exactly like the Plug pass:

- every static ``test "name"`` (block ``do`` or one-line ``do:``) becomes a
  ``test <name>`` symbol; a test inside the one describe level ExUnit allows
  is qualified as ``describe <scope>/test <name>``;
- refs the walk put on the enclosing MODULE and that sit inside the exact
  test body are re-attributed to that test symbol; a nested symbol's refs
  (a def or defmodule inside the body) keep their owner;
- the ``test`` macro's own bare-call ref/site is dropped — it is not a use
  of a local ``test/2``.

Only static string names are indexed: interpolation, escapes and dynamic
expressions are left alone (zero-FP). ``describe`` is a scope, not a symbol;
``setup``/``@tag`` and calls outside a test body stay module-owned. Modules
without ``use ExUnit.Case`` (custom case templates included) are untouched.
"""

from dataclasses import dataclass, field

from tree_sitter import Node

from zhao.packs import ExtractedRef, ExtractedSymbol
from zhao.packs.elixir_plug import _call_kw, _modules, _uses_module
from zhao.packs.elixir_resolve import (
    _NON_STATEMENT,
    _Result,
    arguments,
    clause_body_range,
    do_block,
    first_argument,
    text,
)

EXUNIT_CASE = frozenset({"ExUnit.Case"})


@dataclass
class _Acc:
    tests: list[ExtractedSymbol] = field(default_factory=list)
    # (call start, call end, body start, body end, test np, module np)
    spans: list[tuple[int, int, int, int, str, str]] = field(default_factory=list)


def _escape(segment: str) -> str:
    """Percent-encode a literal name_path segment: ``%`` first so a literal
    ``%2F`` cannot collide with an escaped ``/``."""
    return segment.replace("%", "%25").replace("/", "%2F")


def _static_string(node: Node | None) -> str | None:
    """The text of a static string argument, else None.

    Interpolated and escaped strings are dynamic for naming purposes and stay
    unindexed. An empty literal is a legal static name.
    """
    if node is None or node.type != "string":
        return None
    if any(c.type in ("interpolation", "escape_sequence") for c in node.children):
        return None
    content = [c for c in node.children if c.type == "quoted_content"]
    if len(content) > 1:
        return None
    return text(content[0]) if content else ""


def _keyword_do_value(call: Node) -> Node | None:
    """The value of a one-line ``..., do: expr`` call, if any."""
    args = arguments(call)
    if args is None:
        return None
    for child in args.children:
        if child.type != "keywords":
            continue
        for pair in child.children:
            key = pair.child_by_field_name("key")
            value = pair.child_by_field_name("value")
            if (key is not None and value is not None
                    and text(key).rstrip().rstrip(":") == "do"):
                return value
    return None


def _container_statements(call: Node) -> list[Node]:
    """Statements of a module/describe container, block or one-line form."""
    db = do_block(call)
    if db is not None:
        return [c for c in db.children if c.type not in _NON_STATEMENT]
    value = _keyword_do_value(call)
    return [value] if value is not None else []


def _walk_container(statements: list[Node], full: str, prefix: str,
                    acc: _Acc, *, in_describe: bool = False) -> None:
    """Collect test symbols one module/describe level deep.

    Only module bodies and the one describe level ExUnit accepts are
    containers: a ``test`` call inside a function, another test or an invalid
    nested describe is never scanned, and unrelated macros elsewhere in the
    AST stay unchanged.
    """
    for ch in statements:
        kw = _call_kw(ch)
        if kw == "test":
            name = _static_string(first_argument(ch))
            if name is None:
                continue
            np = f"{full}/{prefix}test {_escape(name)}"
            body_start, body_end, body_status = clause_body_range(ch)
            acc.tests.append(ExtractedSymbol(
                np, "test", ch.start_byte, ch.end_byte,
                body_start, body_end, body_status,
            ))
            acc.spans.append((ch.start_byte, ch.end_byte,
                              body_start, body_end, np, full))
        elif kw == "describe":
            if in_describe:
                continue  # ExUnit rejects nested describe: leave it alone
            # A dynamic describe scope cannot qualify its tests statically;
            # leave the whole subtree untouched rather than guess.
            name = _static_string(first_argument(ch))
            if name is None:
                continue
            _walk_container(
                _container_statements(ch), full,
                f"{prefix}describe {_escape(name)}/", acc, in_describe=True,
            )


def exunit_pass(root: Node, out: _Result) -> None:
    """Add ExUnit test symbols and re-attribute their body refs in ``out``."""
    acc = _Acc()
    for full, db in _modules(root, None):
        if not _uses_module(db, EXUNIT_CASE):
            continue
        _walk_container(
            [c for c in db.children if c.type not in _NON_STATEMENT], full, "", acc,
        )
    if not acc.tests:
        return

    macro_calls = {(s, e) for s, e, _bs, _be, _np, _full in acc.spans}

    def inside_test(ref: ExtractedRef) -> tuple[str, str] | None:
        for _s, _e, bs, be, np, full in acc.spans:
            # Only refs the structural walk put on the enclosing MODULE move;
            # a nested symbol's refs keep their owner. The body range, not the
            # whole call, keeps the test name/options and surrounding calls
            # with the module.
            if bs <= ref.start_byte and ref.end_byte <= be and ref.in_symbol == full:
                return np, full
        return None

    refs = []
    for r in out.refs:
        # The `test` macro's own bare-call ref/site is not a use of test/2.
        if (r.start_byte, r.end_byte) in macro_calls:
            continue
        owner = inside_test(r)
        if owner is not None:
            refs.append(ExtractedRef(
                r.target_name, r.kind, r.start_byte, r.end_byte, owner[0],
            ))
        else:
            refs.append(r)
    sites = [s for s in out.sites if (s[0], s[1]) not in macro_calls]
    out.refs = refs
    out.sites = sorted(sites, key=lambda s: s[0])
    out.symbols = sorted(out.symbols + acc.tests, key=lambda s: s.start_byte)