"""ElixirPack: the pack contract surface (bug f6fc93e).

Thin dispatch over the single shared walk in zhao.packs.elixir and the
resolution impl in zhao.packs.elixir_resolve (language-abstraction.md §2).
"""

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
        r = _walk(tree)
        return r.symbols, r.refs, r.imports

    # --- resolution capabilities (language-abstraction.md §2) --------------

    def analyze(self, tree: Tree) -> Analysis:
        r = _walk(tree)
        return Analysis(r.bindings, r.sites, None)

    def module_candidates(self, file: str, module: str) -> list[str]:
        return _ex_module_candidates(file, module)

    def map_module(self, file: str, module: str, exists) -> str | None:
        from zhao.resolve_modules import _exactly_one

        return _exactly_one(self.module_candidates(file, module), exists)

    def target_ids(self, file, name, plain_ids, analysis_for, hop_mapper) -> list[int]:
        return _ex_target_ids(file, name, plain_ids, analysis_for, hop_mapper)
