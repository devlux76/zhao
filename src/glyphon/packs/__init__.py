"""LanguagePack protocol + registry (m1.md §3.2).

Also hosts the content-addressed parse cache. storage.md §5 sanctions tree
caching ("trees cached per (path, revision)"); here the cache is keyed by
sha256(source) because that digest is exactly what ``graph.replace_file``
receives and what the ``File`` node stores. It lets the store layer recover
the source bytes it needs for ``sig_hash`` and conservative resolution
(rule-0 binding analysis) without widening the pinned ``replace_file`` /
``resolve_ref`` signatures. The cache is bounded (LRU), in-memory only, and
never written to disk.
"""

import hashlib
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from tree_sitter import Tree


@dataclass(frozen=True)
class ExtractedSymbol:
    name_path: str  # "Class/method", slash-delimited enclosing scopes
    kind: str  # "function" | "class" | "method"
    start_byte: int  # whole definition (incl. decorators)
    end_byte: int
    body_start: int  # body block only
    body_end: int


@dataclass(frozen=True)
class ExtractedRef:
    target_name: str  # identifier text, or dotted text for attribute calls
    kind: str  # "call" | "attribute_call"
    start_byte: int
    end_byte: int
    in_symbol: str | None  # name_path of innermost enclosing symbol


@dataclass(frozen=True)
class ExtractedImport:
    module: str  # dotted module name as written (leading dots preserved)
    names: list[str]  # BOUND local names (alias when present); [] for plain import
    source_names: list[str]  # ORIGINAL names parallel to `names` (helper as h ->
    # names ["h"], source_names ["helper"]); [] for plain import
    alias: str | None  # `import m as a` -> "a"


Extraction = tuple[list[ExtractedSymbol], list[ExtractedRef], list[ExtractedImport]]


class LanguagePack(Protocol):
    language_id: str
    extensions: tuple[str, ...]

    def parse(self, source: bytes) -> Tree: ...

    def extract(self, tree: Tree, source: bytes) -> Extraction:
        """Tolerant: never raises on bad syntax (m1.md §3.2)."""
        ...


# --- content-addressed parse cache ----------------------------------------

_CACHE_MAX = 128
_SOURCE_CACHE: OrderedDict[str, bytes] = OrderedDict()


def remember_source(source: bytes) -> str:
    """Record source bytes under their sha256 hex digest; returns the digest."""
    digest = hashlib.sha256(source).hexdigest()
    _SOURCE_CACHE[digest] = source
    _SOURCE_CACHE.move_to_end(digest)
    while len(_SOURCE_CACHE) > _CACHE_MAX:
        _SOURCE_CACHE.popitem(last=False)
    return digest


def cached_source(digest: str) -> bytes | None:
    """Source bytes previously seen by a pack's parse(), or None."""
    data = _SOURCE_CACHE.get(digest)
    if data is not None:
        _SOURCE_CACHE.move_to_end(digest)
    return data


# --- registry --------------------------------------------------------------


def get_pack(language_id: str) -> LanguagePack:
    """Registry lookup; KeyError if unknown."""
    return _REGISTRY[language_id]


def pack_for_path(path: str) -> LanguagePack | None:
    """Pick a pack by file extension; None if unsupported."""
    suffix = Path(path).suffix.lower()
    for pack in _REGISTRY.values():
        if suffix in pack.extensions:
            return pack
    return None


from glyphon.packs.python import PythonPack  # noqa: E402  (registry bootstrap)

_REGISTRY: dict[str, LanguagePack] = {"python": PythonPack()}