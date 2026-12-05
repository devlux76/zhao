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
4. **Slice 4 — Remaining Packs (`zhao-pack-typescript`, `zhao-pack-go`, `zhao-pack-java`):**
   Build each in its own standalone checkout against the frozen SDK.

---

## 6. Verified Seam Pins for Remaining Core Slices (`#92`–`#94`)

- **State & Journal Paths (`#92`):** `<state_dir>/repos/<sha256(str(canonical_root))[:16]>` (`ZHAO_STATE_DIR` or `platformdirs.user_data_dir("zhao")`) with sibling `<store_path>.journal/journal.db`; `activate_repo` preserves full `str(exc)` on `StoreLockedError` and runs `journal.recover_on_activate` **before** `indexer.index_repo`.
- **v2 `zhao.sdk` Signatures (`#92`, `#93`):** `pack.parse(path, source)` takes **2 args** (use `store.parse_cached(pack, rel, source)`); `pack.extract(tree, source)` returns an `Extraction` dataclass (`.symbols`, `.refs`, `.imports`, not a 3-tuple); `pack.rename_import_sites(tree)` yields `RenameImportSite` dataclasses; `pack.has_global_symbol_name` (not v1 `has_global_function_name`); zero `getattr(pack, ...)` probes (`test_architecture_gates.py` enforced); `DYNAMIC_REF_KIND` excluded from `unresolved` and `external`.
- **`mcp>=2.3,<3` Server Contract (`#94`):** Import `Context, MCPServer` from `mcp.server.mcpserver` (`FastMCP` does not exist in `mcp 2.x`) and `CallToolResult, TextContent, ToolAnnotations` from `mcp.types`; return `CallToolResult` directly with `structured_output=False`; key session state on `ctx.session._connection.state` + `exit_stack`; never place `".py"` or language names in `@server.tool(description=...)` string literals (`test_no_language_literals_in_core`).

---

## 7. Deferred: Commit Replay — Pack Evaluation & Tool-Use Training Corpus

Status: **documentation only, not scheduled.** No work starts until the v2
core (Slice 1) and the first language pack (Slice 2, §5) are complete.
Related: [evaluation.md](../evaluation.md), [tool-surface.md](../tool-surface.md).

### 7.0. Summary

Replay takes real commits from real repositories and re-performs each change
through the Zhao MCP surface, step by step, against a checkout of the parent
commit. One engine produces two outputs:

1. **Training traces** (primary, §7.1–§7.6): verified, tool-correct agent
   trajectories that users turn into a LoRA (or other PEFT adapter) for their
   preferred coding model, so smaller models actually use Zhao and use it
   competently.
2. **Pack evaluation** (§7.7–§7.8): per-language structural coverage, resolution
   accuracy and model-in-the-loop scores on real-world code.

The two share the hunk→operation planner and executor; evaluation is the
training-data pipeline with a scorer attached instead of an exporter.

### 7.1. Problem: small models don't use the tool

v1 experience: the smaller the model, the less likely it is to call Zhao at
all, and the less competently it does when it does. We cannot tune and ship
an adapter for every model. We can ship the **tools and recipe** so a user
produces one for theirs, from public repos or from their own code.

Failure modes the corpus must target (v1 observation for the first; the rest
are hypotheses to confirm in the R2 baseline, §7.10):

| # | Failure mode | Trace feature that addresses it |
|---|---|---|
| F1 | Never calls Zhao; edits with built-in text tools or prints code | Every edit task is solved via Zhao calls only |
| F2 | Calls Zhao but feeds line numbers, diffs, or whole files | Targets are always `path` + `name_path`; code snippets only |
| F3 | Edits blind (no navigation) | Plan-derived navigation precedes every edit (§7.3.3) |
| F4 | Skips preview, or previews and never applies | `apply=false` → read preview → `apply=true` |
| F5 | Gives up or flails on the first structured refusal | Happy path only: navigation supplies what avoids the refusal in the first place (§7.3.4) |
| F6 | Uses `text_edit` for everything | `text_edit` only where structural ops cannot express the hunk |
| F7 | Malformed tool-call arguments | Exact live schemas; exporter uses the model's own chat template (§7.5) |
| F8 | Renames by hand, file by file | Graph rename with `uses`/`impact` first |

### 7.2. Principles

- **Every tool result in a trace is real.** Calls are executed against a real
  Zhao server on a real checkout; responses are recorded, never authored.
- **Happy path only.** No trace contains a model mistake, even one followed
  by a recovery. Small models trained on mistake→recovery learn to make the
  mistake first, then recover; they do not learn to recover. Mistakes found
  in any source are removed and the trace rewritten as if they never
  happened (§7.3.4, §7.4.1). Garbage in, garbage out.
- **No Claude-authored dataset content.** Anthropic's terms rule out using
  Claude outputs, or traces of real Claude sessions, to train other models.
  Claude may *select, rank and label* traces produced by other means (§7.4.1);
  no text, tool call or rationale written by Claude enters a dataset, and no
  Claude session is recorded as a trace. Every trace records the
  provenance of every assistant turn.
- **Only verified traces ship.** A trace is kept only if its final tree
  passes the acceptance checks in §7.3.5.
- **Regenerate, don't patch.** Traces record the tool surface version (`SURFACE`),
  Zhao version and pack versions. When the surface changes, re-run the
  generator; the dataset is a build product of (manifest, Zhao version).
- **Core stays lean.** Replay ships as a separate optional distribution
  (`zhao-replay`) against the public `zhao.sdk` / MCP surface. Core gains no
  training or git-mining dependencies.
- **User data stays local.** Generating from a private repo runs entirely on
  the user's machine; nothing is uploaded.

### 7.3. Trace generation pipeline

```
manifest ─► select commits ─► plan (hunk → ops) ─► execute via MCP ─► verify ─► annotate ─► canonical JSONL
                                   ▲                    │
                                   └── navigation synthesis
```

#### 7.3.1 Commit selection

Per repo (from the manifest, §7.6.1, or a user-supplied local path):

- Non-merge commits whose diff touches source in a language with an installed
  pack; exclude vendored, generated and lockfile paths.
- Size window: default 5–300 changed source lines; configurable.
- Exclude docs-only, CI-only, formatting-only (AST-equivalent pre/post) and
  version-bump commits.
- Prefer commits that also change tests (behavioural oracle for §7.7 Tier C).
- Stratify so cross-file changes (signature changes, renames, moves) are
  over-represented relative to their natural frequency; F8 needs them.
- Record commit date (contamination analysis for evaluation, §7.8).

#### 7.3.2 Planner: hunk → operation

Parse pre- and post-image with the pack; map each changed region to the
innermost enclosing symbol(s) in the pre-image (by `name_path`). Classify:

| Change shape | Operation(s) |
|---|---|
| Body of existing symbol changed, signature unchanged | `replace_body` |
| Signature (and maybe body) changed | `uses`/`impact` → `replace_body include_signature=true` (+ caller edits) |
| Identifier changed consistently at definition and all resolved uses | `rename` (preview → apply) |
| New symbol | `insert_adjacent` relative to nearest pre-image sibling |
| Removed symbol | `uses` → `delete` |
| New file | `create_file` |
| Multi-site change meant to be atomic | `apply_batch` |
| Comment-only / non-symbol region / unparseable region | `text_edit` (labelled, see §7.7 coverage) |

Rename detection must be conservative: if Zhao's `rename` preview reports
sites the real commit did not change (or vice versa), fall back to per-site
edits and log the discrepancy as a pack finding (§7.7 Tier B).

Comments: a comment inside a replaced body travels with the snippet. A
comment change outside any structural target needs `text_edit`. Both are
reproduced from the real commit so the trace is faithful, but comment-only
hunks are tagged so they can be down-weighted or dropped at export.

#### 7.3.3 Navigation synthesis

A trace that only contains edit calls teaches blind editing (F3). Before the
edits, prepend the reads an agent would need, derived from the plan:

- `activate_repo` (once per episode), then `where` or `outline` to locate each
  target, `inspect` for each symbol to be replaced.
- `uses`/`impact` before any signature change, `delete` or `rename`.
- `search` when the plan touches many structurally similar sites.

Rules: reads are budgeted (realistic `budget`, follow cursors only when
needed); no read whose result the trace never uses; order varied within
valid constraints (seeded) so the model doesn't memorise a fixed script.

#### 7.3.4 Error-free by construction

Traces show no failed calls. Instead, the happy path carries the step that
makes the error impossible, so the model learns the habit rather than the
detour:

| Error a model would hit | Happy-path habit in the trace |
|---|---|
| `ambiguous_target` | navigation returns the full `name_path`; the edit uses it |
| `unknown_target` | the target comes from a `where`/`outline` result, never from memory |
| `stale_revision` | `inspect` immediately before the edit, pinning that revision |
| `syntax_rejected` | preview (`apply=false`), confirm `parse: clean`, then apply |
| `scope_uncertain` | `uses` before `rename`; per-site edits where the pack is unsure |
| `overlap_conflict` | one `apply_batch` per non-overlapping edit set |

**Tool reports are not mistakes.** Some structured responses are the tool
doing its job on the happy path and stay in traces: a `delete` preview
listing dependents, a `rename` preview with uncertain sites, `truncated:
true` with a cursor. The test: would a competent agent have avoided the
response with information it already had? If yes, it's a mistake and is
cleaned; if no, it's information and stays.

Error recovery is still *measured* (§7.9) and can be revisited as an ablation
(e.g. loss-masked mistake turns), but it is not in the default dataset.

#### 7.3.5 Verification (gate for inclusion)

1. **Fidelity (strict):** every byte outside declared splice ranges is
   identical to the pre-image. Any violation is a Zhao bug: file it, drop
   the trace.
2. **Equivalence to the real commit (normalised):** the final tree's
   changed files are AST-equivalent to the real post-image after stripping
   comments and normalising whitespace/formatting. Byte-exact match is
   *not* required.
3. **Parse/check clean:** `diagnostics` clean; `check` passes where the pack
   has a container check.
4. **Optional behavioural check:** where the repo's tests run in a
   container, the commit's own tests pass.

#### 7.3.6 Annotation: the assistant's words

Tool calls alone are not a trajectory; the assistant also says why. Two
options, both recorded with provenance:

- **Template** (deterministic, default): short, plain rationales from the
  plan ("`parse_frame` has 3 callers; checking impact before changing its
  signature").
- **Teacher** (optional): an open-weight model whose licence permits use of
  its outputs for training writes brief rationale for a fixed trace. Never
  Claude (§7.2). It may not add, remove or alter any tool call; output is
  validated against the trace and rejected otherwise.

The **user turn** is the task statement: a *directed* variant (names the
symbols) and a *behavioural* variant (describes the problem, from the linked
issue/PR where available). Statements are checked for answer leakage (no
verbatim code from the post-image).

### 7.4. Data mix

| Source | Content | Role |
|---|---|---|
| S1 Replay | §7.3 synthetic, verified traces | Coverage, correctness, volume |
| S2 Teacher runs | Tier C (§7.7) runs by open-weight models whose licences permit training on their outputs, cleaned (§7.4.1) and passing every gate | Natural reasoning and exploration |
| S3 Drills | Short single-call examples per tool and argument shape | Fixes F2/F7 cheaply |
| S4 Preference pairs (stage 2) | Chosen: Zhao trajectory · Rejected: same task via line-number/text edits, or skipped preview | DPO/ORPO after SFT if SFT alone doesn't move F1/F6; rejected examples are contrasted, never imitated |

Starting ratio is an open question (§7.11); the exporter takes weights.

#### 7.4.1 Selecting and cleaning S2 traces

Raw runs from teacher models (e.g. DeepSeek; check each model's licence)
contain mistakes, dead ends and redundant reads. Pipeline:

1. **Select.** A judge ranks and labels runs: task solved, Zhao used
   throughout, quality of reasoning. Claude may act as judge here; its
   output is labels and scores only, stored as metadata, never as dataset
   text.
2. **Label segments.** The judge (or deterministic rules where possible)
   marks each turn: necessary step, harmless exploration, redundant read,
   mistake, recovery from a mistake.
3. **Clean.** Drop mistake and recovery turns and redundant reads. Where a
   later step depended on information from a dropped turn, move the
   happy-path habit (§7.3.4) into its place. Rationale text is kept from the
   teacher (trimmed) or replaced by templates; it is never rewritten by
   Claude.
4. **Re-execute.** Replay the cleaned call sequence against a fresh checkout
   so every tool result, revision and handle is real again (§7.2). Keep only
   if it passes §7.3.5 and contains no failed call.

#### 7.4.2 Teacher sources: diversity and provenance

S2 runs come from a **diverse mix** of models, so the cleaned dataset does
not inherit one model's habits or phrasing. The free models on OpenCode are
the default pool, alongside open-weight models with known licences.

Engineering and privacy requirements:

- **Per-turn provenance.** Every teacher turn records provider, model ID
  as served and date. Used for the diversity check and for debugging data
  quality by source.
- **Drop by source.** `zhao-replay purge --model <id>` removes every trace
  (and derived export) containing a given model's turns, e.g. when one
  source turns out to degrade quality.
- **Public code only on free/stealth endpoints.** Free-tier and stealth
  providers may retain prompts and outputs. Only manifest (public) repos are
  sent to them, never a user's private repo.
- **Diversity check.** Report the share of the cleaned dataset per model
  family; cap any single source (default 30%).

### 7.5. Formats and export

**Canonical trace (JSONL, one episode per line):**

```json
{
  "id": "py/<repo>/<sha>/v1",
  "meta": {"language": "python", "repo": "<url>", "commit": "<sha>", "parent": "<sha>",
           "license": "<spdx>", "surface": 1, "zhao": "<ver>", "packs": {"python": "<ver>"},
           "statement_variant": "behavioural", "source": "S1",
           "provenance": {"assistant_turns": "template"},
           "split": "train", "verify": {"fidelity": true, "ast_equivalent": true, "check": "pass"}},
  "tools": [ /* exact MCP tool schemas captured from the live server */ ],
  "messages": [
    {"role": "system", "content": "<Zhao server instructions + harness preamble>"},
    {"role": "user", "content": "<task statement>"},
    {"role": "assistant", "content": "<rationale>", "tool_calls": [{"name": "where", "arguments": {...}}]},
    {"role": "tool", "name": "where", "content": "<recorded result>"}
  ]
}
```

**Exporter:** `zhao-replay export --tokenizer <hf-model-id-or-path>` renders
episodes through the target model's **own** chat template
(`apply_chat_template(messages, tools=...)`); we never hand-write per-model
templates. Output: tokenised or templated JSONL with an assistant-only loss
mask (tool results and user turns masked). Over-length episodes are dropped,
not truncated mid-call; the drop count is reported.

**Reference recipe:** a documented LoRA SFT config for a common open-source
trainer, with suggested defaults and the eval command (§7.9). Adapters are the
user's; we ship the recipe, not weights (we may publish reference adapters
later; see §7.6.2).

### 7.6. Corpus sources and licensing

#### 7.6.1 Manifest

The repo stores a manifest, not code: per language, a list of
`{url, commit_range, license (SPDX), test_command?, image?, split}`.
Repos are chosen for a spread of styles (library, framework-heavy app, CLI,
metaprogramming-heavy), a size window (~10k–300k LOC of the language) and
runnable tests where possible. Any OSI licence is acceptable for
**referenced** repos: we replay their changes to measure and train our tool;
we do not relicense or vendor their code.

`zhao-replay` also accepts a local path, so users generate traces from their
own repositories (the most valuable data for their adapter).

#### 7.6.2 Generated artefacts

Traces and exported datasets contain verbatim upstream code. They are
build products, not committed to this repository. Before any public release
of a dataset or adapter, review licences per manifest entry (licence is
recorded in every trace's `meta`).

### 7.7. Evaluation tiers (same engine)

- **Tier A — Deterministic replay (no model).** §7.3.2–§7.3.5 without annotation.
  Per pack, report: % of commits fully replayed and verified; **structural
  coverage** (% of hunks expressible with structural ops; `text_edit` share
  split into comment-only vs code); fidelity violations (must be 0); planner
  discrepancies. CI-suitable.
- **Tier B — Resolution accuracy.** At each replayed commit, compare
  `where`/`uses`/`impact` with an independent oracle (the language's
  compiler/language server). Precision/recall per pack; generalises
  `eval/m1_resolution`, `eval/go_resolution`.
- **Tier C — Model in the loop.** Model receives the task statement and the
  parent checkout with Zhao; scored by (1) Zhao gates (apply failures,
  fidelity, wrong-target, fallback rate), (2) behavioural tests from the real
  commit, (3) touched-symbol precision/recall vs the real commit via an
  oracle that does not import Zhao, (4) tokens/calls/time. Always run a
  text-tools baseline with the same model. Reset mode (reset to the real
  parent before each task; keep the Zhao index warm to exercise freshness)
  is primary; chained mode (continue from the model's own state) is a
  separate drift metric.

### 7.8. Splits and contamination

- Split **by repository**, never by commit: held-out repos per language are
  used only for evaluation.
- Prefer evaluation commits dated after the base model's training cutoff;
  report results by date bucket.
- Teacher runs (S2) are only generated on train-split repos.

### 7.9. Measuring an adapter

Run Tier C on held-out repos for: base model + text tools, base model + Zhao,
adapter + Zhao. Report per language:

- **Tool adoption** — % of edit tasks where the model edits via Zhao (F1).
- **Structural share** — % of edits via structural ops vs `text_edit` (F6).
- **Navigate-before-edit**, **preview-before-apply** rates (F3, F4).
- **First-attempt success** — % of Zhao calls that succeed without a refusal
  the model could have avoided (the happy-path habits of §7.3.4 at work).
- **Recovery rate** — % of structured refusals followed by a successful retry (F5).
- Apply-failure rate, fidelity violations, wrong-target edits.
- Task success (behavioural tests), tokens, wall time.

An adapter "works" when tool adoption and recovery rate rise without task
success falling relative to the base model with text tools.

### 7.10. Milestones

| Id | Scope | Exit |
|---|---|---|
| R0 | After Slice 2: planner + executor + verifier for `zhao-pack-python`, one repo | Tier A numbers: replay rate, structural coverage, fidelity = 0 |
| R1 | Navigation synthesis, happy-path habits, template annotation, canonical JSONL | ≥N verified traces across ≥5 repos for that pack (N set at R0) |
| R2 | Exporter + reference recipe; baseline Tier C on one small open model | Base-model failure-mode profile (confirms §7.1 table); one LoRA trained and measured per §7.9 |
| R3 | Remaining packs; Tier B; S2 teacher runs with select/clean/re-execute (§7.4.1) | Per-pack Tier A/B report; mixed-source dataset |
| R4 | S4 preference pairs if SFT plateaus on F1/F6 | Measured delta vs SFT-only |
| R5 | Zhao Golf (§7.12), solo then swarm track | Published per-pack golf scores |

### 7.11. Open questions

1. Data volume needed to move tool adoption for a ~10B model: unknown; R2
   measures a curve (e.g. 1k/3k/10k episodes).
2. S1:S2:S3 ratio.
3. Template vs teacher annotation: does rationale quality matter for small
   models, or only call correctness?
4. Whether to include `check: true` gating in traces by default (needs
   container images at generation time).
5. Handling commits that are partially inexpressible: drop, or keep with the
   `text_edit` remainder (teaches honest fallback, risks F6)?
6. Initial repo list per language.
7. Ablation, after the happy-path baseline: does a small share of
   loss-masked mistake turns improve recovery without raising the mistake
   rate? Default stays happy-path only until measured.

### 7.12. Zhao Golf: the smallest competent model

Goal: find the smallest model that codes competently through Zhao. Lowest
parameter count wins. This sets the floor for what users can run locally, and
the cost of each agent in a swarm.

**Why the swarm matters.** One agent doing issue triage or PR review repair
gets efficiency from Zhao. Many agents working on the same codebase at once
get something they lack without it. Reads are concurrent, and writes are
serialised per repo. Each edit is an all-or-nothing transaction pinned to a
revision, so a stale pin is refused rather than overwriting a neighbour's
work. `uses`/`impact` show which other code an edit touches before it lands.
Text editing has none of this, so it degrades as agents are added. The
competent-model floor times the swarm size is the economic case.

**Course.** Held-out Tier C tasks (§7.7) per language, reset mode. Fixed
harness, tool surface and prompts across entrants.

**Competence bar (par).** Defined per pack before any entrant is scored.
Suggested starting point:

- task success at least that of a reference model using plain text tools on
  the same tasks;
- apply-failure rate <1%, 0 fidelity violations, 0 wrong-target edits;
- Zhao used for ≥95% of edits; first-attempt success above a set threshold
  (§7.9).

**Entrants.** A size ladder across several model families, each in three
conditions: base, prompt-only (verified traces in context), and base + LoRA
from the replay corpus. Score per pack: the smallest model, and the
condition, that makes par. Report the whole curve, not only the winner: per
family, size against each metric.

**Swarm track.** N agents (e.g. 1, 4, 16, 64) of the golf winner on one repo,
each with its own task, run concurrently over one Zhao server. Measure:

- tasks completed per hour, and per GPU-hour or per dollar;
- lost writes (must be 0) and fidelity violations (must be 0);
- `stale_revision` refusals per completed task, and how many resolve with a
  single re-read;
- lock wait time and server latency (p50/p95) as N grows;
- merged-result correctness: full test suite after all agents finish.

Same track with plain text tools as the baseline.

**Training note.** In a swarm, a `stale_revision` caused by another agent's
write is information, not a mistake. The agent could not have known (§7.3.4
test). Swarm training traces therefore include the re-read on a concurrent
change as part of the happy path. Generate them by replaying several commits
concurrently against one checkout.

**Dependencies.** The swarm track needs real per-repo concurrency over HTTP.
Today every tool call on a repo is serialized behind one lock (P0, #199).
Run it only after #199 ships. The solo track only needs R2.

### Repository-aware validation extension (#223 backport)

The SDK retains `PACK_API_VERSION = 1` with two additive optional hooks:

```python
BaseLanguagePack.validate_source(root: str, path: str, source: bytes) -> Mapping[str, Any] | None
CheckSpec.for_repo: Callable[[CheckSpec, str], tuple[CheckSpec, Mapping[str, Any]]] | None
```

`root` is the active repository's canonical absolute root. `path` is relative
to it. A source verdict has `ok: bool`, `errors: list` of byte-range records,
optional `metadata` (JSON-compatible pack-owned data), and optional
`error_code`/`detail` for unavailable validation. The default `None` leaves
the tree-sitter verdict in force. The whole post-image is validated: a pack
must not use pre-existing errors to suppress newly introduced errors. The
core combines tree errors with the pack's verdict and blocks mutation before
journaling if either fails. Diagnostics expose unavailable checks as
`validation_error`; an empty `parse_errors` alone does not prove validation
ran.

`for_repo` returns a resolved check spec and metadata. It may raise the
public SDK `CheckTargetError(message, metadata)` when the target cannot be
resolved. Checks expose that metadata; refresh warns, skips the unresolved
spec, and continues with the other specs. A refresh where all specs were
skipped fails; having no declared specs is still valid zero-pack operation.

Language/runtime policy stays in standalone packs. Existing packs inherit
the optional no-op method; target-aware packs require a core wheel that
contains this extension. No grammar, Python version resolver, or additional
core dependency is introduced.
