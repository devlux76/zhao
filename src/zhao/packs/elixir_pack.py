"""ElixirPack: the pack contract surface (bug f6fc93e).

Thin dispatch over the single shared walk in zhao.packs.elixir and the
resolution impl in zhao.packs.elixir_resolve (language-abstraction.md §2).
"""

from collections import OrderedDict

from tree_sitter import Node, Tree

import tree_sitter_elixir
from tree_sitter import Language, Parser
from zhao.packs import Analysis, Extraction, remember_source
from zhao.packs.checks import ELIXIR_CHECK, CheckSpec
from zhao.packs.elixir import _walk
from zhao.packs.elixir_heads import delete_line_has_peers, is_declaration_head
from zhao.packs.elixir_modrefs import reference_segment_range
from zhao.packs.rename import reference_name
from zhao.packs.elixir_noise import display_target_name as _display_target_name
from zhao.packs.elixir_resolve import (
    definition_name_range,
    module_candidates as _ex_module_candidates,
    target_ids as _ex_target_ids,
)

_ELIXIR_PARSER = Parser(Language(tree_sitter_elixir.language()))
_ELIXIR_CALLEES = {"call": ("function", "target")}
_ELIXIR_MEMBERS = {"dot": "right"}


# id(tree) -> (tree, _Result): extract() and analyze() both derive from ONE
# shared _walk pass (bug db6a7da). Trees come from the content-addressed
# parse_source cache, so one cold file otherwise pays two full walks. The
# memo strong-refs the tree (id can never be recycled while the entry
# lives); _walk's result is final after it returns (all frozen).
_WALK_MEMO: "OrderedDict[int, tuple]" = OrderedDict()
_WALK_MEMO_MAX = 128


def _walk_cached(tree: Tree):
    hit = _WALK_MEMO.get(id(tree))
    if hit is not None and hit[0] is tree:
        return hit[1]
    r = _walk(tree)
    _WALK_MEMO[id(tree)] = (tree, r)
    _WALK_MEMO.move_to_end(id(tree))
    while len(_WALK_MEMO) > _WALK_MEMO_MAX:
        _WALK_MEMO.popitem(last=False)
    return r


class ElixirPack:
    language_id = "elixir"
    extensions = (".ex", ".exs")
    # bug 9fae8d0: Elixir has no module<->file naming rule; the core resolves
    # module -> file from the indexed defmodules (resolve_modules._mapped_
    # module), with module_candidates (.ex/.exs convention) as fallback only.
    uses_indexed_modules = True

    def check_spec(self) -> CheckSpec:
        return ELIXIR_CHECK

    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None:
        return definition_name_range(tree.root_node, byte)

    # Optional read hook (issue #43): is this exact USES span a def clause's
    # declaration name for ``name_path``? read.uses drops only those, so a
    # definition head is never a use of itself while the indexed refs
    # (rename coverage) stay untouched.
    def is_declaration_head(
        self, tree: Tree, start: int, end: int, name_path: str
    ) -> bool:
        return is_declaration_head(tree, start, end, name_path)

    # Optional write hook (issue #43): delete splices whole lines, so a
    # second statement beside the target on one line must refuse it.
    def delete_line_has_peers(self, source: bytes, start: int, end: int) -> bool:
        return delete_line_has_peers(source, start, end)

    def reference_name_node(self, node: Node) -> Node | None:
        if node.type == "unary_operator":  # Elixir @attribute or &function/arity
            operator = node.child_by_field_name("operator")
            operand = node.child_by_field_name("operand")
            if operator is None or operand is None:
                return None
            if operator.type == "@" and operand.type == "identifier":
                return node  # the whole @name node is the renamed range
            if operator.type != "&" or operand.type != "binary_operator":
                return None
            operator = operand.child_by_field_name("operator")
            if operator is None or operator.type != "/":
                return None
            node = operand.child_by_field_name("left")
            if node is None:
                return None
        return reference_name(node, _ELIXIR_CALLEES, _ELIXIR_MEMBERS, ("identifier",))

    # Optional core hook (zhao.rename_sites.reference_name_range): selects the
    # rewritten segment of a dotted alias token for module refs (bug 2504510).
    reference_segment_range = staticmethod(reference_segment_range)

    def rename_import_sites(self, tree: Tree) -> tuple[()]:
        # Rename sites for qualified calls come from resolved graph edges.
        return ()

    def sibling_scope(self, name_path: str) -> str:
        """Bug 0386dbb: function name_paths are ``Mod/fun/arity`` (the module
        is ONE dotted segment), so a sibling shares the MODULE scope: drop the
        arity AND the function segment. Attributes (``Mod/@name``) and plain
        module name_paths keep the generic drop-one rule. ``name/arity`` (a
        module-less def, invalid Elixir or a bare snippet) scopes to the file
        root."""
        parent, _, tail = name_path.rpartition("/")
        if not parent:
            return ""
        if tail.isdigit():
            return parent.rpartition("/")[0]
        return parent

    def has_global_function_name(self, name_path: str) -> bool:
        """Whether the name includes the module, function and arity."""
        return name_path.rpartition("/")[2].isdigit() and bool(self.sibling_scope(name_path))

    def parse(self, source: bytes) -> Tree:
        remember_source(source)
        return _ELIXIR_PARSER.parse(source)

    def extract(self, tree: Tree, source: bytes) -> Extraction:
        r = _walk_cached(tree)
        return r.symbols, r.refs, r.imports

    # --- resolution capabilities (language-abstraction.md §2) --------------

    def analyze(self, tree: Tree) -> Analysis:
        r = _walk_cached(tree)
        return Analysis(r.bindings, r.sites, None)

    def module_candidates(self, file: str, module: str) -> list[str]:
        return _ex_module_candidates(file, module)

    def map_module(self, file: str, module: str, exists) -> str | None:
        from zhao.resolve_modules import _exactly_one

        return _exactly_one(self.module_candidates(file, module), exists)

    def target_ids(self, file, name, plain_ids, analysis_for, hop_mapper) -> list[int]:
        return _ex_target_ids(file, name, plain_ids, analysis_for, hop_mapper)

    def display_target_name(self, target_name: str) -> str:
        """Diagnostics display: dot-free ref target -> name_path format
        (bug 5f38e6d). Storage keeps the dot-free encoding — the frozen core
        refuses dotted targets."""
        return _display_target_name(target_name)
