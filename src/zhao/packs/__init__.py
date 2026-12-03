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
from typing import Callable, Iterable, Protocol

from tree_sitter import Node, Tree
from zhao.packs.checks import CheckSpec


# body_status (bug 914582b): body_start/body_end are ALWAYS real byte offsets.
# A symbol with no single splice-able body says so here instead; writers refuse
# on this status, never on the offsets.
BODY_OK = "ok"
BODY_EMPTY = "empty"  # empty or missing do-block: nothing to splice into
BODY_AMBIGUOUS = "ambiguous"  # several clauses/definitions share this name_path


@dataclass(frozen=True)
class ExtractedSymbol:
    name_path: str  # "Class/method", slash-delimited enclosing scopes
    kind: str  # "function" | "class" | "method"
    start_byte: int  # whole definition (incl. decorators)
    end_byte: int
    body_start: int  # body block only (real offset, see body_status)
    body_end: int
    body_status: str = BODY_OK  # "ok" | "empty" | "ambiguous"

CALL_REF_KIND = "call"  # ExtractedRef.kind for plain call references
# ExtractedRef.kind for remote calls into stdlib/dependency/Erlang modules
# (bug 5f38e6d): STAYS resolvable (a repo that defines the module still
# resolves it — zero-FP), but when it never resolves it is EXTERNAL, not a
# broken call: the unresolved counts (status, diagnostics, index reports)
# skip kind external_call.
EXTERNAL_REF_KIND = "external_call"
ATTRIBUTE_REF_KIND = "attribute_call"  # `q.name(...)`; resolved only by packs
# that set ``resolves_module_attributes`` (Python: module-qualified calls)
# Kinds the rule engine attempts (everything else — attribute_call — is
# dynamic/unresolvable by design and stays unresolved).
RESOLVABLE_REF_KINDS = frozenset({CALL_REF_KIND, EXTERNAL_REF_KIND})


@dataclass(frozen=True)
class ExtractedRef:
    target_name: str  # canonical_target() of identifier/dotted text (single-line)
    kind: str  # "call" | "attribute_call" | "external_call" (bug 5f38e6d:
    # external_call is resolution-attempted but counted as external, not
    # unresolved, when it does not resolve)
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
RenameImportSite = tuple[Node, str, str, int]  # source name, bound name, module, statement start


@dataclass(frozen=True)
class Analysis:
    """Uniform binding/import/export analysis the core rule engine consumes
    (language-abstraction.md §2). Produced by ``LanguagePack.analyze``; the
    core never inspects the concrete pack types, only these fields:

    bindings: the pack's rule-0 Bindings, duck-typed on ``module_defs`` /
        ``module_other`` / ``functions`` / ``classes`` (both packs expose them).
    import_sites: [(start_byte, end_byte, ExtractedImport)] in source order,
        letting the core scope-limit rule-1/rule-2 to imports VISIBLE in the
        ref's scope chain (m1.2.md §5b.3).
    exports: pack export visibility for the rule-2 target hop (a TSExports for
        TypeScript, m3.md §3.5); None for Python, whose hop uses import_sites.
    """

    bindings: object
    import_sites: list
    exports: object | None = None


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

    def check_spec(self) -> CheckSpec | None: ...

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

    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None:
        """Identifier span at a stored definition start, if recognized."""
        ...

    def rename_import_sites(self, tree: Tree) -> Iterable[RenameImportSite]:
        """Source-name nodes of imports that may need edits during rename."""
        ...

    def reference_name_node(self, node: Node) -> Node | None:
        """Identifier naming the referenced symbol in the exact AST node of a
        USES edge, or None (not renameable here). Core checks its text."""
        ...

    def sibling_scope(self, name_path: str) -> str:
        """OPTIONAL (bug 0386dbb): the scope a SIBLING definition of
        ``name_path`` shares — insert_adjacent's collision gate prefixes the
        snippet's name_paths with it. Callers must use
        ``getattr(pack, "sibling_scope", None)`` and fall back to dropping
        the last ``/``-segment (the generic nesting rule); packs whose
        name_paths carry a non-scope tail (Elixir's ``/arity``) override it.
        """
        ...

    # --- resolution capabilities (language-abstraction.md §2) --------------
    # The core rule engine (resolve._resolve_core) is language-neutral; these
    # capabilities move the REMAINING language-specific resolution behavior
    # (analysis dispatch, module-candidate generation, the import/re-export
    # target hop) behind the pack so resolve.py never branches on ``lang``.

    def analyze(self, tree: Tree) -> Analysis:
        """Uniform binding/import/export analysis for the ref's file's bytes.
        Wraps the pack's analyze_bindings/analyze_imports[/analyze_exports]."""
        ...

    def module_candidates(self, file: str, module: str) -> list[str]:
        """Pack-specific module->file candidate list (Python ancestor source
        roots; TS relative/bare). Pure GENERATION — the core applies the
        presence probe + selection rule (see map_module)."""
        ...

    def map_module(self, file: str, module: str, exists: Callable[[str], bool]) -> str | None:
        """module -> the selected present repo file, or None. ``exists`` is the
        core's presence probe (graph- or map-backed). The selection ALGORITHM
        stays language-neutral in core (exactly-one for Python, first-present
        for TS — frozen m1.2 behavior); this method is the polymorphic seam
        that picks it without a ``lang`` string branch in the core."""
        ...

    def target_ids(self, file: str, name: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
        """Pack-specific import/re-export target hop (Python one-hop __init__
        re-export; TS named/default/re-export). Core supplies plain_ids (direct
        DEFINES lookup), analysis_for (target file's Analysis) and hop_mapper
        (module -> unique present file). Conservative: zero false positives."""
        ...


def parse_source(pack: LanguagePack, path: str, source: bytes) -> Tree:
    """Path-aware parse with getattr fallback to parse() (m1.2.md §3).

    Centralizes the optional ``parse_path`` dispatch so the indexer and the
    resolver pick the right grammar (TS .tsx) without widening pack signatures.
    Implementations are expected to remember_source() for the source cache.

    db6a7da: results are memoized by (language, path, sha256(source)) — a
    Tree is a pure function of those, and one incremental refresh otherwise
    re-parses every touched file (TS grammar dispatch depends on PATH, so
    the path is part of the key; the same bytes parsed as two paths may
    differ). Trees are immutable and every consumer only walks them.
    """
    # Registration runs on hits too: the source cache is smaller than this one,
    # so a cached tree's bytes may have been evicted (b30e826 follow-up).
    digest = remember_source(source)
    key = (pack.language_id, path, digest)
    tree = _TREE_CACHE.get(key)
    if tree is not None:
        _TREE_CACHE.move_to_end(key)
        return tree
    parse_path = getattr(pack, "parse_path", None)
    if parse_path is not None:
        tree = parse_path(path, source)
    else:
        tree = pack.parse(source)
    _TREE_CACHE[key] = tree
    _TREE_CACHE.move_to_end(key)
    while len(_TREE_CACHE) > _TREE_CACHE_MAX:
        _TREE_CACHE.popitem(last=False)
    return tree


# --- content-addressed parse cache ----------------------------------------

_CACHE_MAX = 128
_SOURCE_CACHE: OrderedDict[str, bytes] = OrderedDict()
_TREE_CACHE_MAX = 256
_TREE_CACHE: OrderedDict[tuple, Tree] = OrderedDict()
_EXTRACTION_CACHE: OrderedDict[tuple, Extraction] = OrderedDict()


def extract_cached(pack: LanguagePack, path: str, source: bytes) -> Extraction:
    """``pack.extract`` memoized by (language, suffix, sha256(source)) (db6a7da).

    Extraction is a pure function of the bytes plus the grammar; the
    incremental refresh re-extracts files it did not change (it only needs
    their imports for the IMPORTS-edge diff), so without this every
    apply/undo re-walked every touched tree (~10 ms/file on Elixir).
    Returned tuples are shared: treat them, and the Extracted* items inside,
    as read-only — the same convention as _ANALYSIS_CACHE's values."""
    # The suffix is part of the key: it selects the grammar (TypeScript .tsx
    # vs .ts), so identical bytes can extract differently (b30e826 follow-up).
    # Registration runs on hits too (round 2): a cached extraction must not
    # leave its bytes unregistered after the source cache evicted them.
    key = (pack.language_id, grammar_suffix(path), remember_source(source))
    hit = _EXTRACTION_CACHE.get(key)
    if hit is not None:
        _EXTRACTION_CACHE.move_to_end(key)
        return hit
    out = pack.extract(parse_source(pack, path, source), source)
    _EXTRACTION_CACHE[key] = out
    _EXTRACTION_CACHE.move_to_end(key)
    while len(_EXTRACTION_CACHE) > _TREE_CACHE_MAX:
        _EXTRACTION_CACHE.popitem(last=False)
    return out


def grammar_suffix(path: str) -> str:
    """Lower-cased file suffix, which selects the grammar (.ts vs .tsx).

    Every analysis/extraction cache key includes it: identical bytes under
    two suffixes can parse, extract and analyze differently (round 2)."""
    return Path(path).suffix.lower()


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


def check_specs() -> Iterable[CheckSpec]:
    for pack in _REGISTRY.values():
        if (spec := pack.check_spec()) is not None:
            yield spec


from zhao.packs.elixir_pack import ElixirPack  # noqa: E402  (registry bootstrap)
from zhao.packs.go import GoPack  # noqa: E402  (registry bootstrap)
from zhao.packs.python import PythonPack  # noqa: E402
from zhao.packs.typescript import TypeScriptPack  # noqa: E402

_REGISTRY: dict[str, LanguagePack] = {
    "python": PythonPack(),
    "typescript": TypeScriptPack(),
    "go": GoPack(),
    "elixir": ElixirPack(),
}
