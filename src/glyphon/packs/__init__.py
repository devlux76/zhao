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
    target_name: str  # canonical_target() of identifier/dotted text (single-line)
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


def canonical_target(text: str) -> str:
    """Single-line canonical form of a ref target name (bug e82ec42).

    Attribute/member chains can span lines; the raw node text then carries
    newlines + indentation, which ladybug's parallel COPY CSV reader rejects
    ("Quoted newlines are not supported"). Collapsing every whitespace run to
    one space makes the stored name single-line and layout-independent, so
    the bulk (CSV) and incremental (per-file) paths store IDENTICAL names.
    Resolution is unchanged: identifiers have no whitespace (no-op), and
    dotted targets stay dotted — resolve.py rejects "." targets by design.
    """
    return " ".join(text.split())


class LanguagePack(Protocol):
    language_id: str
    extensions: tuple[str, ...]

    def parse(self, source: bytes) -> Tree: ...

    def parse_path(self, path: str, source: bytes) -> Tree:
        """OPTIONAL path-aware parse (m1.2.md §3).

        Packs whose grammar depends on the file extension (e.g. TypeScript
        dispatching .tsx -> tsx grammar) implement this. Callers must use
        ``getattr(pack, "parse_path", None)`` and fall back to ``parse()``
        when it is absent (see ``parse_source``); the Python pack omits it.
        """
        ...

    def extract(self, tree: Tree, source: bytes) -> Extraction:
        """Tolerant: never raises on bad syntax (m1.md §3.2)."""
        ...


def parse_source(pack: LanguagePack, path: str, source: bytes) -> Tree:
    """Path-aware parse with getattr fallback to parse() (m1.2.md §3).

    Centralizes the optional ``parse_path`` dispatch so the indexer and the
    resolver pick the right grammar (TS .tsx) without widening pack signatures.
    Implementations are expected to remember_source() for the source cache.
    """
    parse_path = getattr(pack, "parse_path", None)
    if parse_path is not None:
        return parse_path(path, source)
    return pack.parse(source)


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


def supported_extensions() -> frozenset[str]:
    """Union of all pack extensions (lowercase, leading dot). m1.4 §2.3:
    lets the indexer's walk filter files without constructing a Path per
    candidate (the suffix decision is identical to pack_for_path's)."""
    return frozenset(e for p in _REGISTRY.values() for e in p.extensions)


from glyphon.packs.python import PythonPack  # noqa: E402  (registry bootstrap)
from glyphon.packs.typescript import TypeScriptPack  # noqa: E402

_REGISTRY: dict[str, LanguagePack] = {"python": PythonPack(), "typescript": TypeScriptPack()}