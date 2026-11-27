"""ElixirPack: the pack contract surface (bug f6fc93e).

Thin dispatch over the single shared walk in zhao.packs.elixir and the
resolution impl in zhao.packs.elixir_resolve (language-abstraction.md §2).
"""

from collections import OrderedDict

from tree_sitter import Tree

import tree_sitter_elixir
from tree_sitter import Language, Parser
from zhao.packs import Analysis, Extraction, remember_source
from zhao.packs.checks import ELIXIR_CHECK, CheckSpec
from zhao.packs.elixir import _walk
from zhao.packs.elixir_resolve import (
    definition_name_range,
    module_candidates as _ex_module_candidates,
    target_ids as _ex_target_ids,
)

_ELIXIR_PARSER = Parser(Language(tree_sitter_elixir.language()))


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

    def check_spec(self) -> CheckSpec:
        return ELIXIR_CHECK

    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None:
        return definition_name_range(tree.root_node, byte)

    def rename_import_sites(self, tree: Tree) -> tuple[()]:
        # Rename sites for qualified calls come from resolved graph edges.
        return ()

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
