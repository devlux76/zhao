# Zhao Clean Rewrite — Standalone Core & Language-Pack Plugin Spec (Issue #79)

Status: v2.2 (Source of Truth) · Author: Carbon · Incorporating Sol & Neon
Reviews (#79, #80). Acceptance tests:
[pack-plugin-split-tests.md](pack-plugin-split-tests.md).

## 1. Architectural Mandate: Clean Rewrite

Zhao is executing a **clean rewrite of the core engine** around a strict,
standalone language-pack plugin boundary:

1. **Free Core (`zhao` / `zhao-mcp`):** Public-domain, language-neutral
   structural code-editing engine, MCP server, and public Pack SDK (`zhao.sdk`).
   Boots and operates cleanly with **zero installed packs** and **zero
   `tree-sitter-<lang>` grammar dependencies**.
2. **Separately Marketed Language Packs (`zhao-pack-<lang>`):** Independent
   distributions built from **separate checkouts/repositories** against the
   public `zhao.sdk` wheel, discovered at runtime via
   `importlib.metadata.entry_points(group="zhao.packs")`. Each pack owns its
   grammar dependency, version, release cadence, and commercial/open license.
3. **Dropped Legacy Baggage (Explicitly Out of Scope):**
   - Legacy v1 Ladybug store migrations (`elixir_extract`, `ts_suffix_analysis`,
     `uses_single_edge`, `ALTER TABLE` backfills). Stores carry
     `STORE_SCHEMA_VERSION = "2"` in `Meta`; any mismatched or unreadable store
     is quarantined and rebuilt cleanly on `activate_repo` (the graph is a
     disposable index; journal recovery stays intact).
   - Frozen M0 `src/zhao/spike/`, `qdrant-client` in core dependencies,
     `GLYPHON_*` environment fallbacks, `_REGISTRY` monkeypatch shims, and
     v1 500-line horizontal module splits.
4. **Dogfooding Coexistence & `v2` Integration Branch:** Keep `main` and the
   existing v1 checkout untouched for active internal dogfooding. Create an
   isolated rewrite integration branch **`v2`** (with a dedicated linked
   worktree for workers, and legacy v1 `state:ready` cards parked before auto
   planner ticks) so all rewrite Slice PRs target `v2`, cutting `main` over
   only after the Release Slice Gate passes.

---

## 2. Repository & Package Topology

```text
# Core repository (public domain — free engine + public SDK)
zhao/
  pyproject.toml            # ONLY: tree-sitter, ladybug, mcp, platformdirs
  src/zhao/
    sdk.py                  # Public Pack SDK (PACK_API_VERSION = 1; stdlib + tree_sitter ONLY, pytest-free)
    sdk_testing.py          # Reusable pack conformance helpers (`zhao.sdk_testing`)
    plugins.py              # Entry-point discovery, version/conflict isolation
    paths.py                # Canonical root + symlink-safe path containment
    store.py                # Ladybug schema v2, locks, generic per-pack Meta stamps
    resolver.py             # Shared conservative 0-FP rule engine (cold + incremental)
    indexer.py              # Repo walk, cold bulk load, targeted index_paths()
    nav.py                  # status, outline, inspect (+body), where, uses, impact, search, diagnostics
    journal.py              # SQLite pre-image undo journal + recovery
    tx.py                   # Unified atomic multi-file repo transaction + rename
    checks.py               # Read-only Docker snapshot check runner
    mcp_server.py           # MCP stdio + --http server (per-session repo, per-repo RLock)
    cli.py                  # `zhao packs list`, `zhao images refresh`

# Separate checkout / repository per language pack (own license & release)
zhao-pack-python/
  pyproject.toml            # depends on zhao>=0.2,<1, tree-sitter-python>=0.23
  src/zhao_pack_python/     # imports ONLY zhao.sdk, tree_sitter, tree_sitter_python

zhao-pack-elixir/
  pyproject.toml            # depends on zhao>=0.2,<1, tree-sitter-elixir==0.3.5
  src/zhao_pack_elixir/     # imports ONLY zhao.sdk, tree_sitter, tree_sitter_elixir
```

### Strict Dependency DAG
`sdk` → `plugins` / `paths` → `store` → `resolver` → `indexer` → `nav` →
`journal` → `tx` / `checks` → `mcp_server` / `cli`.
- **Zero upward or circular imports.** Every `src/zhao/*.py` imports cleanly as
  the first module in a fresh Python process.
- **`zhao.sdk` imports zero other `zhao.*` modules.** Packs never see Ladybug,
  MCP, SQLite, or private core internals.

---

## 3. Public Pack SDK (`zhao.sdk`, `PACK_API_VERSION = 1`)

### Core Data Types

```python
PACK_API_VERSION = 1

BODY_OK = "ok"
BODY_EMPTY = "empty"
BODY_AMBIGUOUS = "ambiguous"

CALL_REF_KIND = "call"            # unresolved -> counted in `unresolved`
EXTERNAL_REF_KIND = "external"    # attempted; if unresolved -> counted in `external`
DYNAMIC_REF_KIND = "dynamic"      # never attempted (e.g. receiver/attribute call)

@dataclass(frozen=True)
class ExtractedSymbol:
    name_path: str
    kind: str
    start_byte: int
    end_byte: int
    body_start: int
    body_end: int
    body_status: str = BODY_OK
    signature: str | None = None  # optional override; else derived from source[start_byte:body_start]

@dataclass(frozen=True)
class ExtractedRef:
    target_name: str
    kind: str                     # CALL_REF_KIND | EXTERNAL_REF_KIND | DYNAMIC_REF_KIND
    start_byte: int
    end_byte: int
    in_symbol: str | None

@dataclass(frozen=True)
class ExtractedImport:
    module: str
    names: tuple[str, ...]
    source_names: tuple[str, ...]
    alias: str | None = None

@dataclass(frozen=True)
class Extraction:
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
    bindings: ScopeBindings
    import_sites: Sequence[tuple[int, int, ExtractedImport]]
    exports: object | None = None

@dataclass(frozen=True)
class RenameImportSite:
    name_start: int
    name_end: int
    source_name: str
    bound_name: str
    module: str
    statement_start: int

@dataclass(frozen=True)
class UncertaintySite:
    file: str
    start_byte: int
    end_byte: int
    reason: str
    in_symbol: str | None = None

@dataclass(frozen=True)
class RenameContext:
    """Read-only repository view passed to pack.extra_rename_uncertainty."""
    path: str
    name_path: str
    sym: Mapping[str, Any]
    sites: Sequence[Mapping[str, Any]]
    pack_files: Callable[[], Sequence[str]]
    read_source: Callable[[str], bytes | None]
    outline: Callable[[str], Sequence[Mapping[str, Any]]]
```

### `BaseLanguagePack` Contract (Zero `getattr` Probes)

```python
class BaseLanguagePack(ABC):
    api_version: int = PACK_API_VERSION
    language_id: str                  # e.g. "python", "elixir"
    display_name: str                 # e.g. "Python", "Elixir"
    pack_version: str = "0.1.0"
    extract_version: str = "1"        # bump invalidates File.sha256 for this pack
    resolution_version: str = "1"     # bump re-resolves stored Refs for this pack
    extensions: tuple[str, ...]       # lowercase with leading dot: (".py",)
    uses_indexed_modules: bool = False
    default_indent: str = "    "

    # --- Parsing & Extraction (stateless; core owns all caching) ---
    @abstractmethod
    def parse(self, path: str, source: bytes) -> Tree:
        """Tolerant tree-sitter parse. `path` allows extension-sensitive
        grammar selection (e.g. .tsx vs .ts) in a single uniform method."""

    @abstractmethod
    def extract(self, tree: Tree, source: bytes) -> Extraction:
        """Tolerant AST extraction; never raises on syntax errors."""

    # --- Conservative Resolution ---
    @abstractmethod
    def analyze(self, tree: Tree) -> Analysis: ...

    def module_candidates(self, file: str, module: str) -> Sequence[str]:
        return ()

    def map_module(self, file: str, module: str, exists: Callable[[str], bool]) -> str | None:
        return select_unique_present(self.module_candidates(file, module), exists)

    def target_ids(
        self, file: str, name: str,
        plain_ids: Callable[[str, str], Sequence[int]],
        analysis_for: Callable[[str], Analysis | None],
        hop_mapper: Callable[[str], str | None],
    ) -> Sequence[int]:
        return plain_ids(file, name)

    # --- Addressing & Read Conventions ---
    def matches_bare_name(self, name_path: str, bare_name: str) -> bool:
        return name_path.endswith("/" + bare_name)

    def sibling_scope(self, name_path: str) -> str:
        return name_path.rsplit("/", 1)[0] if "/" in name_path else ""

    def has_global_symbol_name(self, name_path: str) -> bool:
        return False

    def is_declaration_head(self, tree: Tree, start: int, end: int, name_path: str) -> bool:
        return False

    def display_target_name(self, target_name: str) -> str:
        return target_name

    # --- Structural Write & Graph-Checked Rename ---
    def delete_line_has_peers(self, tree: Tree, source: bytes, start: int, end: int) -> bool:
        return False

    def is_renameable_symbol(self, sym: Mapping[str, Any]) -> bool:
        return True

    def is_valid_identifier(self, name: str, kind: str = "") -> bool:
        """Pack-owned identifier & keyword validation for rename targets
        (e.g. Elixir allows trailing `?`/`!` and module aliases; Go/TS enforce
        their own reserved words) so core never hardcodes Python rules."""
        return bool(name) and name.isidentifier()

    def rename_identifier(self, name_path: str) -> str:
        return name_path.rsplit("/", 1)[-1]

    def renamed_name_path(self, name_path: str, new_name: str) -> str:
        scope = self.sibling_scope(name_path)
        return f"{scope}/{new_name}" if scope else new_name

    @abstractmethod
    def definition_name_range(self, tree: Tree, byte: int) -> tuple[int, int] | None: ...

    @abstractmethod
    def reference_name_node(self, node: Node) -> Node | None: ...

    def reference_segment_range(
        self, node: Node, old: bytes, own: bytes | None = None
    ) -> tuple[int, int] | None:
        return None

    def rename_import_sites(self, tree: Tree) -> Iterable[RenameImportSite]:
        return ()

    def is_reexport_import(self, file: str, module: str) -> bool:
        return False

    def is_non_code_span(self, tree: Tree, start: int, end: int) -> bool:
        """True ONLY if [start, end) lies inside a comment or a pack-proven
        inert documentation construct (e.g. a Python module/class/function
        expression-statement docstring or Elixir @doc/@moduledoc text).
        Ordinary string literals and atoms (e.g. `getattr(obj, "old_name")`,
        `REGISTRY["old_name"]`, `apply(Mod, :old_name, args)`) MUST return
        False so potential runtime-dispatch targets remain `scope_uncertain`
        under `strict=True`."""
        return False

    def extra_rename_uncertainty(self, ctx: RenameContext) -> Iterable[UncertaintySite]:
        return ()

    # --- Optional Container Check ---
    def check_spec(self) -> CheckSpec | None:
        return None
```

### SDK Utilities Provided by `zhao.sdk`
`ThreadLocalParser`, `canonical_target`, `select_unique_present`,
`select_first_present`, `definition_at`, `name_range`, `reference_name`,
`whole_word_ranges`, `enclosing_symbol`, `CheckSpec`, `Diagnostic`,
`json_diagnostics`, `file_diagnostics`.

---

## 4. Core Engine Semantics (Clean v2 Improvements)

1. **Zero-Pack Core Value & Self-Contained `text_edit` Revisions:** With zero
   packs installed, `zhao-mcp` activates any repository, enforces symlink-safe
   path containment (`outside_active_root`), performs revision-pinned
   `text_edit` and atomic multi-file `apply_batch` on any regular
   text/config/code file, and provides full `undo` (`path` or `batch_id`).
   - **Pack-free revision pinning:** `text_edit(..., revision=None,
     apply=False)` reads the live pre-image (additionally verifying against the
     indexed hash when the file is indexed) and **returns `revision` (the
     pre-image SHA-256)** in `{ok, revision, diff, bytes_changed}` so callers
     pin `revision` directly on `apply=True` without any shell escape.
   - Calling a pack-dependent tool (`outline`, `inspect`, `replace_body`,
     `insert_adjacent`, `delete`, `rename`, `diagnostics`) on an extension with
     no installed pack returns a structured `unsupported_language` refusal
     naming the file suffix.
2. **Fault-Isolated Plugin Discovery (`zhao.plugins`):**
   - Loads `importlib.metadata.entry_points(group="zhao.packs")` sorted by
     `(ep.name, ep.value)`, filtered by `ZHAO_ENABLED_PACKS` /
     `ZHAO_DISABLED_PACKS`.
   - Catches import/init exceptions (`load_failed`), `api_version !=
     PACK_API_VERSION` (`incompatible_api_version`), duplicate `language_id`,
     and overlapping `extensions` (`extension_conflict`), recording structured
     entries in `pack_errors` without crashing startup.
   - `status` reports `packs: [{language_id, display_name, pack_version,
     extensions}]` and `pack_errors: [...]`. CLI `zhao packs list [--json]`
     surfaces the same state.
3. **Tracked + Untracked Walk & Self-Contained Retrieve → Inspect → Edit Loop:**
   - **Gitignore-respecting walk (`zhao.indexer`):** Walks both **tracked and
     untracked** non-ignored regular files beneath `repo.root` (`git ls-files
     --cached --others --exclude-standard -z` in Git worktrees; `os.scandir`
     with standard build/venv excludes outside Git) so newly created files are
     immediately indexable without `git add`.
   - **Bounded signatures & pinned body slices (`zhao.nav`):** `outline` and
     `inspect` include a bounded `signature` derived from
     `source[start_byte:body_start]` (whitespace-normalized/trimmed, or
     `ExtractedSymbol.signature` when provided by the pack), and `inspect`
     returns `revision` + opt-in pinned `body` (`include_body: bool = True`
     default) from the verified snapshot so agents never need raw file reads.
4. **One Unified Repo Transaction (`zhao.tx`):**
   - Single-file ops (`replace_body`, `insert_adjacent`, `delete`, `text_edit`),
     `apply_batch` (supporting multi-file op lists as well as single-path), and
     cross-file `rename` share **one** transaction pipeline:
     1. Read & verify pre-images against indexed/pinned revisions under the
        per-repo `RLock`.
     2. Compute byte-exact post-images (omitting byte-identical files from
        writes and journal entries).
     3. Validate every touched pack-supported file via `pack.parse` (`ERROR` /
        `MISSING` ⇒ `syntax_rejected`) and optional `checks.check_repo`.
     4. Preview (`apply=False`, default) returns `{ok, diff, bytes_changed,
        validation}` and mutates nothing.
     5. Apply (`apply=True`) records pre-images under one `batch_id` in SQLite,
        writes atomically via `tmp+replace`, rolls back and cleans uncommitted
        journal rows on `OSError` (preserving recoverable history if rollback
        itself fails), and runs **targeted `index_paths`** on mutated paths
        rather than re-hashing the entire repository.
5. **Generic Per-Pack Store Stamps (`zhao.store`):**
   - `Meta {k: "pack_extract:<lang>", v: pack.extract_version}`: mismatch clears
     `File.sha256` for `f.lang = $lang` so next index re-extracts that pack's
     files.
   - `Meta {k: "pack_resolve:<lang>", v: pack.resolution_version}`: mismatch
     re-resolves stored `Ref`s for `f.lang = $lang` once on warm open and stamps
     directly on cold bulk index.
6. **Persisted Activation for Ephemeral Stdio Clients (`zhao.mcp_session`):**
   - Harnesses that spawn a short-lived `zhao-mcp` stdio process per tool call
     (CWD outside the workspace) must not lose the active repo between calls.
   - `activate_repo` atomically records each canonical activated root in
     `<ZHAO_STATE_DIR>/activated_roots.json` (flock-guarded `tmp` + `os.replace`).
   - **stdio only:** when a connection holds no root and `root` is omitted, the
     server re-attaches the unique persisted root that still has a store
     (recover + warm open, no forced cold reindex). Several persisted roots
     return `ambiguous_root` with `roots: [...]`, so concurrent desktop sessions
     pass explicit `root="<repo>"` with zero cross-repo clobbering.
   - An explicit `root="<repo>"` re-attaches any persisted root in the same way;
     a root never passed to `activate_repo` still refuses `no_active_repo`.
   - `--http` never auto-attaches persisted roots: per-connection isolation
     stays strict (explicit `root=` still resolves against a warm store).

---

## 5. Rollout Sequence & SDK Freeze Gate

1. **Slice 1 — Clean Free Core (`zhao`):** Implement `src/zhao/` with zero
   packs and zero grammar wheels; pass all zero-pack unit, transaction, fault
   isolation, and wheel-hygiene gates.
2. **Slice 2 — Reference Pack #1 (`zhao-pack-python`, Separate Checkout):**
   Build `zhao-pack-python` in an independent checkout against the installed
   `zhao` wheel (reusing proven Python AST/scope adapters and resolution
   fixtures where they fit `zhao.sdk`). Install its wheel and pass the full MCP
   `activate_repo` → `index` → `resolve` → `inspect` → `edit` → `rename` →
   `undo` E2E gate.
3. **Slice 3 — Structurally Different Pack #2 (`zhao-pack-elixir`, Separate
   Checkout) → Freeze `PACK_API_VERSION = 1`:** Build `zhao-pack-elixir`
   against `zhao.sdk` to prove `uses_indexed_modules`, `Mod/fun/arity`
   addressing, `BODY_AMBIGUOUS`, clause-head filtering, non-renameable kinds,
   and whole-corpus module rename uncertainty require zero core special cases.
   Freeze `zhao.sdk` (`PACK_API_VERSION = 1`) only after both Python and Elixir
   pass.
4. **Slice 4 — Remaining Packs (`zhao-pack-typescript`, `zhao-pack-go`,
   `zhao-pack-java`):** Build each in its own standalone checkout against the
   frozen SDK.
