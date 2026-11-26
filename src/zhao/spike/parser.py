"""M0 spike parser: tolerant tree-sitter parse + top-level function lookup.

Contract: docs/specs/m0.md §4. Range/Symbol/AmbiguousTarget live here;
validate.py imports Range from this module (one-way dependency).
"""

from dataclasses import dataclass

import tree_sitter
import tree_sitter_python
from tree_sitter import Language, Parser, Tree


@dataclass(frozen=True)
class Range:
    start_byte: int
    end_byte: int


@dataclass(frozen=True)
class Symbol:
    name: str
    kind: str  # "function" in M0
    range: Range  # the whole definition
    body: Range  # the body block only


class AmbiguousTarget(Exception):
    """More than one top-level definition matches the requested name (I2)."""


_PARSER = Parser(Language(tree_sitter_python.language()))


def parse(source: bytes) -> Tree:
    """Parse Python source tolerantly; never raises on bad syntax.

    Error nodes are surfaced by validate(), not here.
    """
    return _PARSER.parse(source)


def find_function(tree: Tree, name: str) -> Symbol | None:
    """Find the top-level function_definition named `name`.

    Includes functions wrapped in decorated_definition: range covers the
    whole definition (decorators too); body is the inner function's body
    block (excludes signature/decorators).
    None if absent; AmbiguousTarget if more than one matches (I2), across
    decorated and plain defs alike.
    """
    matches = []
    for node in tree.root_node.children:
        outer = node
        if node.type == "decorated_definition":
            node = node.child_by_field_name("definition")
            if node is None:
                continue
        if node.type != "function_definition":
            continue
        name_node = node.child_by_field_name("name")
        if name_node is None:
            continue
        if name_node.text.decode("utf-8") == name:
            matches.append((outer, node))
    if len(matches) > 1:
        raise AmbiguousTarget(f"{len(matches)} top-level definitions named {name!r}")
    if not matches:
        return None
    outer, node = matches[0]
    body = node.child_by_field_name("body")
    return Symbol(
        name=name,
        kind="function",
        range=Range(outer.start_byte, outer.end_byte),
        body=Range(body.start_byte, body.end_byte),
    )
