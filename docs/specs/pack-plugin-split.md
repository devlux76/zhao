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
    graphdeps.py            # Import-graph repair & reverse IMPORTS closure
    indexer.py              # Repo walk, cold bulk load, targeted index_paths()
    journal.py              # SQLite pre-image (bytes | None) undo journal, retention & recovery
    nav.py                  # activate_repo, status, outline, inspect (+source/+body), where, uses, impact, search, diagnostics
    checks.py               # Read-only Docker snapshot check runner + refresh_images
    tx_commit.py            # Shared atomic multi-file commit/preview/validate/rollback pipeline
    tx.py                   # create_file, text_edit, replace_body, insert_adjacent, delete, apply_batch
    rename.py               # Graph-checked cross-file preview_rename & apply_rename
    mcp_session.py          # Per-connection active repo state, refcounted handles, JSON wire envelopes
    mcp_server.py           # MCP stdio + --http server (mcp 2.3 MCPServer, 19 language-neutral tools)
    cli.py                  # `zhao packs list`, `zhao images refresh`

# Separate checkout / repository per language pack (own license & release)
zhao-pack-python/
  pyproject.toml            # depends on zhao>=0.2,<1, tree-sitter-python>=0.23
  src/zhao_pack_python/     # imports ONLY zhao.sdk, tree_sitter, tree_sitter_python

zhao-pack-elixir/
  pyproject.toml            # depends on zhao>=0.2,<1, tree-sitter-elixir==0.3.5
  src/zhao_pack_elixir/     # imports ONLY zhao.sdk, tree_sitter, tree_sitter_elixir
```

### Strict Dependency DAG (`<=500` lines per file, zero `.linelimit-ignore`)
`sdk` → `plugins` / `paths` → `store` → `resolver` → `graphdeps` → `indexer` →
`journal` → `nav` → `checks` → `tx_commit` → `tx` / `rename` → `mcp_session` →
`mcp_server` / `cli`.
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
   - **Bounded signatures & pinned source/body slices (`zhao.nav`):** `outline`
     and `inspect` include a bounded `signature` (`Symbol.signature` /
     `source[start_byte:body_start]`), and `inspect` returns `revision` +
     opt-in `source` (`start_byte..end_byte`, `include_source: bool = True`
     default) + opt-in pinned `body` (`body_start..body_end` when
     `body_status == BODY_OK`, `include_body: bool = True` default) from the
     verified snapshot so agents never need raw file reads (`#77`).
4. **One Unified Repo Transaction (`zhao.tx_commit` → `zhao.tx` / `zhao.rename`):**
   - Pack-free `create_file(..., overwrite=False)` (journaled with
     `pre_image = None` so `undo` unlinks newly created files cleanly),
     `text_edit(..., replace_all=False)`, pack-backed `replace_body(...,
     include_signature=False)` (`True` splices `start_byte..end_byte`),
     `insert_adjacent(..., before|after|first_in_body|last_in_body)`,
     `delete(..., force=False)`, multi-file `apply_batch` (including
     `create_file` ops; refusing `empty_batch` and `overlap_conflict`), and
     cross-file `rename` share **one** transaction pipeline (`tx_commit.py`):
     1. Read & verify pre-images against indexed/pinned revisions under the
        per-repo `RLock`.
     2. Compute byte-exact post-images (omitting byte-identical files from
        writes and journal entries).
     3. Validate every touched pack-supported file via `pack.parse(rel, bytes)`
        (`ERROR` / `MISSING` ⇒ `syntax_rejected`) and optional `checks.check_repo`.
     4. Preview (`apply=False`, default) returns `{ok, diff, bytes_changed,
        validation}` and mutates nothing.
     5. Apply (`apply=True`) records pre-images (`bytes | None`) under one
        `batch_id` in SQLite (pruning oldest committed batches beyond
        `max_batches = 20` / `ZHAO_UNDO_ENTRIES`), writes atomically via
        `tmp+replace`, rolls back and cleans uncommitted journal rows on
        `OSError` (preserving recoverable history on `rollback_failed`), and
        runs **targeted `index_paths`** on mutated paths.
5. **Generic Per-Pack Store Stamps (`zhao.store`):**
   - `Meta {k: "pack_extract:<lang>", v: pack.extract_version}`: mismatch clears
     `File.sha256` for `f.lang = $lang` so next index re-extracts that pack's
     files.
   - `Meta {k: "pack_resolve:<lang>", v: pack.resolution_version}`: mismatch
     re-resolves stored `Ref`s for `f.lang = $lang` once on warm open and stamps
     directly on cold bulk index.

---

## 5. Rollout Sequence & SDK Freeze Gate

1. **Slice 1 — Clean Free Core (`zhao`):**
   - **1A (`#82`, merged) & 1B (`#91`, merged):** `sdk`, `sdk_testing`,
     `plugins`, `paths`, `store`, `resolver`, `graphdeps`, `indexer` (77 tests
     green on `v2`).
   - **1C (`#92`):** `journal` + `nav` (`test_journal.py`, `test_nav.py`).
   - **1D (`#93`):** `checks` → `tx_commit` → `tx` / `rename`
     (`test_tx_and_checks.py`, `test_rename.py`).
   - **1E (`#94`):** `cli` + `mcp_session` → `mcp_server` + out-of-tree
     Zero-Pack Wheel E2E Gate (`test_mcp_and_cli.py`,
     `test_zero_pack_wheel_e2e.py`).
2. **Slice 2 — Reference Pack #1 (`zhao-pack-python`, Separate Checkout, `#85` / `#87`–`#90`):**
   Build `zhao-pack-python` in an independent checkout against the installed
   `zhao` wheel; pass `zhao.sdk_testing.assert_conformance` and the live MCP E2E
   gate (`#90`).
3. **Slice 3 — Structurally Different Pack #2 (`zhao-pack-elixir`, Separate Checkout, `#95`) → Freeze `PACK_API_VERSION = 1`:**
   Self-host on **Zhao v2 + `zhao-pack-python`** (`activate_repo` →
   `create_file` → `outline`/`inspect` → `replace_body`/`apply_batch`/`rename` →
   `diagnostics` → `undo`) to build `zhao-pack-elixir` against `zhao.sdk` and
   pass §5 of `pack-plugin-split-tests.md` before freezing `PACK_API_VERSION = 1`.
4. **Slice 4 — Lean 4 (`zhao-pack-lean`):**
   After the core, Python and Elixir gates, prioritize the Lean pack over the
   remaining packs. First retire the parser and project-check feasibility
   risks in [language-packs.md §4.1](../language-packs.md#41-lean-4-v2-plan);
   build it in its own checkout against the frozen SDK.
5. **Slice 5 — Remaining Packs (`zhao-pack-typescript`, `zhao-pack-go`, `zhao-pack-java`):**
   Build each in its own standalone checkout against the frozen SDK.

---

## 6. Verified Seam Pins for Remaining Core Slices (`#92`–`#94`)

- **State & Journal Paths (`#92`):** `<state_dir>/repos/<sha256(str(canonical_root))[:16]>` (`ZHAO_STATE_DIR` or `platformdirs.user_data_dir("zhao")`) with sibling `<store_path>.journal/journal.db`; `activate_repo` preserves full `str(exc)` on `StoreLockedError` and runs `journal.recover_on_activate` **before** `indexer.index_repo`.
- **v2 `zhao.sdk` Signatures (`#92`, `#93`):** `pack.parse(path, source)` takes **2 args** (use `store.parse_cached(pack, rel, source)`); `pack.extract(tree, source)` returns an `Extraction` dataclass (`.symbols`, `.refs`, `.imports`, not a 3-tuple); `pack.rename_import_sites(tree)` yields `RenameImportSite` dataclasses; `pack.has_global_symbol_name` (not v1 `has_global_function_name`); zero `getattr(pack, ...)` probes (`test_architecture_gates.py` enforced); `DYNAMIC_REF_KIND` excluded from `unresolved` and `external`.
- **`mcp>=2.3,<3` Server Contract (`#94`):** Import `Context, MCPServer` from `mcp.server.mcpserver` (`FastMCP` does not exist in `mcp 2.x`) and `CallToolResult, TextContent, ToolAnnotations` from `mcp.types`; return `CallToolResult` directly with `structured_output=False`; key session state on `ctx.session._connection.state` + `exit_stack`; never place `".py"` or language names in `@server.tool(description=...)` string literals (`test_no_language_literals_in_core`).
