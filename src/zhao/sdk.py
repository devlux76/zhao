"""Public language-pack SDK for Zhao (``PACK_API_VERSION = 1``).

This module is the ONLY contract a standalone language pack may depend on.
It imports nothing but the Python standard library and ``tree_sitter``: no
other ``zhao.*`` module, no Ladybug, no MCP, no pytest. Packs implement
:class:`BaseLanguagePack`; the core engine only ever touches the fields and
methods declared here.

The contract is defined by ``docs/specs/pack-plugin-split.md`` section 3.
"""

from __future__ import annotations

import json
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Collection, Iterable, Mapping, Protocol, Sequence

from tree_sitter import Language, Node, Parser, Tree

PACK_API_VERSION = 1

# body_status: body_start/body_end are ALWAYS real byte offsets. A symbol
# with no single splice-able body says so here instead; writers refuse on
# this status, never on the offsets.
BODY_OK = "ok"
BODY_EMPTY = "empty"  # empty or missing body: nothing to splice into
BODY_AMBIGUOUS = "ambiguous"  # several clauses/definitions share the name_path

CALL_REF_KIND = "call"  # unresolved -> counted in `unresolved`
EXTERNAL_REF_KIND = "external"  # attempted; if unresolved -> counted in `external`
DYNAMIC_REF_KIND = "dynamic"  # never attempted (e.g. receiver/attribute call)


@dataclass(frozen=True)
class ExtractedSymbol:
    """One definition the core can address, read and splice."""

    name_path: str
    kind: str
    start_byte: int
    end_byte: int
    body_start: int
    body_end: int
    body_status: str = BODY_OK
    # Optional override; else derived from source[start_byte:body_start].
    signature: str | None = None


@dataclass(frozen=True)
class ExtractedRef:
    """One reference occurrence found in the file."""

    target_name: str
    kind: str  # CALL_REF_KIND | EXTERNAL_REF_KIND | DYNAMIC_REF_KIND
    start_byte: int
    end_byte: int
    in_symbol: str | None


@dataclass(frozen=True)
class ExtractedImport:
    """One import statement / from-import binding."""

    module: str
    names: tuple[str, ...]
    source_names: tuple[str, ...]
    alias: str | None = None


@dataclass(frozen=True)
class Extraction:
    """Everything extraction yields for one file."""

    symbols: tuple[ExtractedSymbol, ...]
    refs: tuple[ExtractedRef, ...]
    imports: tuple[ExtractedImport, ...]


class ScopeRange(Protocol):
    start_byte: int
    end_byte: int
    names: Collection[str]


class FunctionScope(ScopeRange, Protocol):
    has_star: bool


class ClassScope(ScopeRange, Protocol):
    name_path: str


class ScopeBindings(Protocol):
    module_defs: Mapping[str, int]
    module_other: Mapping[str, int]
    functions: Sequence[FunctionScope]
    classes: Sequence[ClassScope]


@dataclass(frozen=True)
class Analysis:
    """Uniform binding/import/export analysis consumed by the rule engine."""

    bindings: ScopeBindings
    import_sites: Sequence[tuple[int, int, ExtractedImport]]
    exports: object | None = None


@dataclass(frozen=True)
class RenameImportSite:
    """Source-name span of one import binding that rename may rewrite."""

    name_start: int
    name_end: int
    source_name: str
    bound_name: str
    module: str
    statement_start: int


@dataclass(frozen=True)
class UncertaintySite:
    """A potential mention the pack could not prove inert."""

    file: str
    start_byte: int
    end_byte: int
    reason: str
    in_symbol: str | None = None


@dataclass(frozen=True)
class RenameContext:
    """Read-only repository view passed to ``extra_rename_uncertainty``."""

    path: str
    name_path: str
    sym: Mapping[str, Any]
    sites: Sequence[Mapping[str, Any]]
    pack_files: Callable[[], Sequence[str]]
    read_source: Callable[[str], bytes | None]
    outline: Callable[[str], Sequence[Mapping[str, Any]]]


class BaseLanguagePack(ABC):
    """Zero-probe contract every standalone language pack implements."""

    api_version: int = PACK_API_VERSION
    language_id: str
    display_name: str
    pack_version: str = "0.1.0"
    extract_version: str = "1"  # bump invalidates File.sha256 for this pack
    resolution_version: str = "1"  # bump re-resolves stored Refs for this pack
    extensions: tuple[str, ...] = ()  # lowercase with leading dot
    uses_indexed_modules: bool = False
    default_indent: str = "    "

    # --- Parsing & Extraction (stateless; core owns all caching) -----------

    @abstractmethod
    def parse(self, path: str, source: bytes) -> Tree:
        """Tolerant tree-sitter parse.

        ``path`` allows extension-sensitive grammar selection (e.g. two
        variants of one language) through a single uniform method.
        """

    @abstractmethod
    def extract(self, tree: Tree, source: bytes) -> Extraction:
        """Tolerant AST extraction; never raises on syntax errors."""

    # --- Conservative Resolution ------------------------------------------

    @abstractmethod
    def analyze(self, tree: Tree) -> Analysis: ...

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        return ()

    def map_module(
        self, file: str, module: str, exists: Callable[[str], bool]
    ) -> str | None:
        return select_unique_present(self.module_candidates(file, module), exists)

    def target_ids(
        self,
        file: str,
        name: str,
        plain_ids: Callable[[str, str], Sequence[int]],
        analysis_for: Callable[[str], Analysis | None],
        hop_mapper: Callable[[str], str | None],
    ) -> Sequence[int]:
        return plain_ids(file, name)

    # --- Addressing & Read Conventions ------------------------------------

    def matches_bare_name(self, name_path: str, bare_name: str) -> bool:
        return name_path.endswith("/" + bare_name)

    def sibling_scope(self, name_path: str) -> str:
        return name_path.rsplit("/", 1)[0] if "/" in name_path else ""

    def has_global_symbol_name(self, name_path: str) -> bool:
        return False

    def is_declaration_head(
        self, tree: Tree, start: int, end: int, name_path: str
    ) -> bool:
        return False

    def display_target_name(self, target_name: str) -> str:
        return target_name

    # --- Structural Write & Graph-Checked Rename --------------------------

    def delete_line_has_peers(
        self, tree: Tree, source: bytes, start: int, end: int
    ) -> bool:
        return False

    def is_renameable_symbol(self, sym: Mapping[str, Any]) -> bool:
        return True

    def is_valid_identifier(self, name: str, kind: str = "") -> bool:
        """Pack-owned identifier & keyword validation for rename targets.

        The core never hardcodes one language's rules.
        """
        return bool(name) and name.isidentifier()

    def rename_identifier(self, name_path: str) -> str:
        return name_path.rsplit("/", 1)[-1]

    def renamed_name_path(self, name_path: str, new_name: str) -> str:
        scope = self.sibling_scope(name_path)
        return f"{scope}/{new_name}" if scope else new_name

    @abstractmethod
    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None:
        """Identifier span at a stored definition start, if recognized."""

    @abstractmethod
    def reference_name_node(self, node: Node) -> Node | None:
        """Identifier naming the referenced symbol in a USES node, or None."""

    def reference_segment_range(
        self, node: Node, old: bytes, own: bytes | None = None
    ) -> tuple[int, int] | None:
        return None

    def rename_import_sites(self, tree: Tree) -> Iterable[RenameImportSite]:
        return ()

    def is_reexport_import(self, file: str, module: str) -> bool:
        return False

    def is_non_code_span(self, tree: Tree, start: int, end: int) -> bool:
        """True ONLY if ``[start, end)`` is comment or proven-inert prose.

        That means a comment or a pack-proven inert documentation construct
        (for example a module/class/function docstring). Ordinary string
        literals and atoms MUST return False so potential runtime-dispatch
        targets remain ``scope_uncertain`` under ``strict=True``.
        """
        return False

    def extra_rename_uncertainty(
        self, ctx: RenameContext
    ) -> Iterable[UncertaintySite]:
        return ()

    def validate_source(self, root: str, path: str, source: bytes) -> Mapping[str, Any] | None:
        """Optional whole-post-image syntax verdict: ok, errors (byte ranges),
        metadata, error_code and detail. Never execute the supplied source.
        Target policy belongs to the pack; None preserves tree-only checks.
        """
        return None

    # --- Optional Container Check -----------------------------------------

    def check_spec(self) -> CheckSpec | None:
        return None


# --- SDK utilities ---------------------------------------------------------


class ThreadLocalParser:
    """One tree-sitter ``Parser`` per thread behind one shared object.

    tree-sitter parsers are not safe to share across threads (they carry
    mutable scan state), while a ``Language`` is immutable and shareable.
    ``language`` may be a ``tree_sitter.Language`` or a zero-argument
    callable returning one, so packs can import their grammar lazily. A
    callable may also return a ready-made parser, which keeps the thread
    isolation check testable without a grammar wheel.
    """

    def __init__(self, language: Any) -> None:
        self._language = language
        self._local = threading.local()

    def parser(self) -> Parser:
        """This thread's parser instance (created on first use)."""
        parser = self._local.__dict__.get("parser")
        if parser is None:
            language = self._language
            if callable(language):
                target = language()
                if isinstance(target, Language):
                    parser = Parser(target)
                else:
                    # A test parser factory: use the ready-made parser as-is.
                    parser = target
            else:
                parser = Parser(language)
            self._local.parser = parser
        return parser

    def parse(self, source: bytes) -> Tree:
        return self.parser().parse(source)


def canonical_target(text: str) -> str:
    """Single-line canonical form of a ref target name.

    Member chains can span lines; the raw node text then carries newlines
    and indentation. Collapsing every whitespace run to one space keeps the
    stored name single-line and layout-independent, so bulk and incremental
    indexing store identical names. Identifiers have no whitespace (no-op).
    """
    return " ".join(text.split())


def select_unique_present(
    candidates: Iterable[str], exists: Callable[[str], bool]
) -> str | None:
    """The single present candidate, or None when zero or several match.

    Ambiguity is a refusal, never a best guess: this is the conservative
    zero-false-positive selection rule.
    """
    present: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if exists(candidate):
            present.append(candidate)
    return present[0] if len(present) == 1 else None


def select_first_present(
    candidates: Iterable[str], exists: Callable[[str], bool]
) -> str | None:
    """The first present candidate in declaration order, or None."""
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if exists(candidate):
            return candidate
    return None


def definition_at(
    node: Node, byte: int, kinds: tuple[str, ...]
) -> Node | None:
    """The outermost node of one of ``kinds`` starting exactly at ``byte``."""
    if node.start_byte == byte and node.type in kinds:
        return node
    for child in node.children:
        found = definition_at(child, byte, kinds)
        if found is not None:
            return found
    return None


def name_range(node: Node | None) -> tuple[int, int] | None:
    """Byte range of a node's ``name`` field, if it has one."""
    name = node.child_by_field_name("name") if node is not None else None
    return (name.start_byte, name.end_byte) if name is not None else None


def reference_name(
    node: Node,
    callee_fields: dict[str, tuple[str, ...]],
    members: dict[str, str],
    idents: tuple[str, ...],
) -> Node | None:
    """Walk a USES node's callee/member chain down to the referenced id.

    ``callee_fields``: call-node type -> fields tried in order for the callee.
    ``members``: member-access type -> its property field.
    ``idents``: node types that name the referenced symbol.
    """
    fields = callee_fields.get(node.type)
    if fields is not None:
        callee = None
        for field in fields:
            callee = node.child_by_field_name(field)
            if callee is not None:
                break
        node = callee
    if node is None:
        return None
    if node.type in members:
        node = node.child_by_field_name(members[node.type])
    if node is not None and node.type in idents:
        return node
    return None


def whole_word_ranges(source: bytes, name: str) -> list[tuple[int, int]]:
    """Ascending whole-word identifier ranges of ``name`` in ``source``.

    Boundary rule: not preceded or followed by ``[A-Za-z0-9_]``, so
    ``use_add`` never yields ``add``. Matches in strings/comments are
    included deliberately: over-flagging is acceptable for the uncertainty
    scan, under-flagging is not.
    """
    if not name:
        return []
    pattern = re.compile(
        rb"(?<![A-Za-z0-9_])" + re.escape(name.encode("utf-8")) + rb"(?![A-Za-z0-9_])"
    )
    return [(m.start(), m.end()) for m in pattern.finditer(source)]


def enclosing_symbol(byte: int, symbols: Iterable[Mapping[str, Any]]) -> str | None:
    """Innermost stored symbol name_path containing ``byte`` (or None)."""
    best: Mapping[str, Any] | None = None
    for symbol in symbols:
        if symbol["start_byte"] <= byte < symbol["end_byte"]:
            if best is None or (
                symbol["start_byte"] >= best["start_byte"]
                and symbol["end_byte"] <= best["end_byte"]
            ):
                best = symbol
    return best["name_path"] if best is not None else None


# --- Container check data & diagnostic adapters ---------------------------


@dataclass(frozen=True)
class Diagnostic:
    path: str
    line: int
    message: str
    column: int | None = None


class CheckTargetError(ValueError):
    """A pack could not resolve its repository-specific check target."""

    def __init__(self, message: str, metadata: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.metadata = dict(metadata or {})


@dataclass(frozen=True)
class CheckSpec:
    image: str
    command: tuple[str, ...]
    extensions: tuple[str, ...]
    build: str | None = None  # Dockerfile text when image is built locally
    whole_project: bool = False
    parse_diagnostics: Callable[[str], list[Diagnostic]] | None = None
    for_repo: Callable[[CheckSpec, str], tuple[CheckSpec, Mapping[str, Any]]] | None = None


def json_diagnostics(output: str) -> list[Diagnostic]:
    """Parse newline-delimited JSON diagnostic objects from check output."""
    diagnostics: list[Diagnostic] = []
    for line in output.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            data = json.loads(line)
            diagnostics.append(Diagnostic(**data))
        except (TypeError, ValueError):
            continue
    return diagnostics


_LOCATION = re.compile(r"^/src/(.+?):(\d+):(?:(\d+):)? (.*)$", re.MULTILINE)


def file_diagnostics(output: str) -> list[Diagnostic]:
    """Parse ``/src/<path>:<line>:<col>: <message>`` diagnostic lines."""
    return [
        Diagnostic(path, int(line), message, int(col) if col else None)
        for path, line, col, message in _LOCATION.findall(output)
    ]


__all__ = [
    "PACK_API_VERSION", "BODY_OK", "BODY_EMPTY", "BODY_AMBIGUOUS",
    "CALL_REF_KIND", "EXTERNAL_REF_KIND", "DYNAMIC_REF_KIND",
    "ExtractedSymbol", "ExtractedRef", "ExtractedImport", "Extraction",
    "ScopeRange", "FunctionScope", "ClassScope", "ScopeBindings",
    "Analysis", "RenameImportSite", "UncertaintySite", "RenameContext",
    "BaseLanguagePack", "ThreadLocalParser",
    "canonical_target", "select_unique_present", "select_first_present",
    "definition_at", "name_range", "reference_name", "whole_word_ranges",
    "enclosing_symbol", "CheckSpec", "CheckTargetError", "Diagnostic", "json_diagnostics",
    "file_diagnostics",
]