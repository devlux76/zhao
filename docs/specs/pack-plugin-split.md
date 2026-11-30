# Standalone Language-Pack Plugin Architecture (Issue #79)

Status: draft v1.0 · Author: Carbon · Supersedes remaining core seams in
[language-abstraction.md](language-abstraction.md). Test spec:
[pack-plugin-split-tests.md](pack-plugin-split-tests.md).

## 1. Goal & Product Boundary

**Zhao (`zhao` / `zhao-mcp`) ships free as a standalone, language-neutral
structural code-editing engine.** Each language pack (`zhao-pack-python`,
`zhao-pack-typescript`, `zhao-pack-go`, `zhao-pack-elixir`, `zhao-pack-java`,
…) is packaged, versioned, licensed, and marketed **separately** as an
installable plugin discovered at runtime via Python entry points.

Hard architectural rules:
1. **Zero language code or grammar dependencies in `zhao` core.** `src/zhao/`
   contains no pack implementations, no `tree-sitter-<lang>` imports, no
   language-specific Cypher queries, no extension checks, and no arity/kind
   conventions.
2. **Zero `getattr(pack, ...)` duck-typing.** Every hook is declared with a
   typed signature and language-neutral default on `BaseLanguagePack`.
3. **Zero-pack operational safety.** `zhao` installs and runs `zhao-mcp`
   cleanly with **0 packs installed** (`status` reports `packs: []`).
4. **Strict one-way dependency.** Packs import **only** `zhao.pack_api` (plus
   `tree_sitter` and their grammar wheel); core never imports any pack package.

---

## 2. Package & Workspace Layout

To preserve single-command CI verification today while producing independent,
separately marketable artifacts, the repository uses a `uv` workspace:

```text
pyproject.toml                        # zhao (free core engine ONLY)
src/zhao/
  pack_api.py                         # Public Pack SDK (PACK_API_VERSION = 1)
  packs/__init__.py                   # Entry-point discovery, registry & parse cache ONLY
packages/
  zhao-pack-python/
    pyproject.toml                    # depends on zhao, tree-sitter-python
    src/zhao_pack_python/             # PythonPack, python_resolve, PYTHON_CHECK
  zhao-pack-typescript/
    pyproject.toml                    # depends on zhao, tree-sitter-typescript
    src/zhao_pack_typescript/         # TypeScriptPack, resolve_ts, TYPESCRIPT_CHECK
  zhao-pack-go/
    pyproject.toml                    # depends on zhao, tree-sitter-go
    src/zhao_pack_go/                 # GoPack, go_resolve, GO_CHECK
  zhao-pack-elixir/
    pyproject.toml                    # depends on zhao, tree-sitter-elixir
    src/zhao_pack_elixir/             # ElixirPack, elixir_*, modrename, ELIXIR_CHECK
```

- **Root `pyproject.toml` (`zhao`):**
  - Runtime `dependencies`: `tree-sitter>=0.25`, `ladybug>=0.22,<0.23`,
    `platformdirs>=4`, `mcp>=2.3,<3`.
  - Move `qdrant-client>=1.12` to `[project.optional-dependencies] spike`;
    exclude `src/zhao/spike` from `[tool.hatch.build.targets.wheel]`.
  - Add `[tool.uv.workspace] members = ["packages/*"]`.
- **Each `packages/zhao-pack-<lang>/pyproject.toml`:**
  - Declares its own `version`, `license` metadata, `tree-sitter-<lang>` pin,
    and entry point:
    ```toml
    [project.entry-points."zhao.packs"]
    python = "zhao_pack_python:create_pack"
    ```
  - Can be built independently (`uv build --package zhao-pack-python`) or
    extracted into a separate commercial repository with zero code edits.

---

## 3. Public Pack SDK (`src/zhao/pack_api.py`)

```python
PACK_API_VERSION = 1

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
class RenameContext:
    """Read-only view supplied to pack.extra_rename_uncertainty (replaces
    direct zhao.graph._rows access in former elixir_modrename.py)."""
    path: str
    name_path: str
    sym: Mapping[str, Any]
    sites: Sequence[Mapping[str, Any]]
    pack_files: Callable[[], Sequence[str]]
    read_source: Callable[[str], bytes | None]
    outline: Callable[[str], Sequence[Mapping[str, Any]]]
```

### `BaseLanguagePack` (typed defaults; subclasses override only what differs)

```python
class BaseLanguagePack(ABC):
    api_version: int = PACK_API_VERSION
    language_id: str                  # e.g. "python"
    display_name: str                 # e.g. "Python"
    pack_version: str = "0.1.0"
    extract_version: str = "1"        # bump invalidates stored File.sha256 for lang
    resolution_version: str = "1"     # bump re-resolves stored Refs for lang once
    extensions: tuple[str, ...]       # lowercase with leading dot: (".py",)
    uses_indexed_modules: bool = False

    # --- Parsing & Extraction ---
    @abstractmethod
    def parse(self, source: bytes) -> Tree: ...

    def parse_path(self, path: str, source: bytes) -> Tree:
        return self.parse(source)

    @abstractmethod
    def extract(self, tree: Tree, source: bytes) -> Extraction: ...

    # --- Resolution ---
    @abstractmethod
    def analyze(self, tree: Tree) -> Analysis: ...

    def module_candidates(self, file: str, module: str) -> list[str]:
        return []

    def map_module(self, file: str, module: str, exists: Callable[[str], bool]) -> str | None:
        return select_unique_present(self.module_candidates(file, module), exists)

    def target_ids(self, file: str, name: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
        return plain_ids(file, name)

    # --- Addressing & Read Surface ---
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

    # --- Write & Graph-Checked Rename ---
    def delete_line_has_peers(self, source: bytes, start: int, end: int) -> bool:
        return False

    def is_renameable_symbol(self, sym: Mapping[str, Any]) -> bool:
        return True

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

    def extra_rename_uncertainty(self, ctx: RenameContext) -> Iterable[dict]:
        return ()

    # --- Container Check ---
    def check_spec(self) -> CheckSpec | None:
        return None
```

### Reusable SDK Helpers in `zhao.pack_api`
- `ThreadLocalParser(language: Language)`: thread-local `tree_sitter.Parser`
  wrapper so packs never share mutable C parser state across HTTP threads.
- **Core owns source caching:** `zhao.packs.parse_source(pack, path, source)`
  calls `remember_source(source)` once before invoking `pack.parse_path(...)`.
  Packs no longer call `remember_source` manually.
- Pure helpers moved from `resolve_modules.py` / `packs/rename.py` /
  `packs/checks.py`: `select_unique_present`, `select_first_present`,
  `canonical_target`, `definition_at`, `name_range`, `reference_name`,
  `whole_word_ranges`, `enclosing_symbol`, `CheckSpec`, `Diagnostic`,
  `json_diagnostics`, `file_diagnostics`.

---

## 4. Divorcing Core Language Marriages (Complete Seam Map)

| Core leak today | Replacement seam |
|---|---|
| `src/zhao/stamp.py` (`ELIXIR_EXTRACT_STAMP = "8"`, `f.lang = 'elixir'`) | Generic per-pack `Meta {k: "pack_extract:<lang>", v: pack.extract_version}` in `graph.init_schema` (migrates legacy `elixir_extract` key transparently when already `"8"`). `ElixirPack.extract_version = "8"`. |
| `src/zhao/indexer.py` (`_TS_ANALYSIS_MARKER`, `legacy_analysis_suffix_repair`) | Generic per-pack `Meta {k: "pack_resolve:<lang>", v: pack.resolution_version}` in `indexer.py` (migrates legacy `ts_suffix_analysis`). `TypeScriptPack.resolution_version = "2"`. |
| `src/zhao/elixir_modrename.py` imported by `rename.py:25,381` | Move module-uncertainty scan into `zhao_pack_elixir` behind `ElixirPack.extra_rename_uncertainty(ctx)`. Delete `src/zhao/elixir_modrename.py`. |
| `src/zhao/resolve_ts.py` & TS helpers in `resolve_modules.py` | Move `resolve_ts.py` into `zhao_pack_typescript`; `TypeScriptPack.map_module` calls `select_first_present`. |
| Python `__init__.py` & `python_resolve` imports in `resolve_modules.py` | Move `_package_init` and single-dot package guard into `PythonPack.map_module` inside `zhao_pack_python`. |
| `parts[-1].isdigit()` in `rename.py:192,208` | `pack.rename_identifier(name_path)` and `pack.renamed_name_path(name_path, new_name)` (`ElixirPack` preserves `/arity`). |
| `parts[-1].isdigit()` & `.` tail in `read.py:150-154,204` | `pack.matches_bare_name(name_path, name)` (queried per file's pack or symbol's pack) and unconditional `pack.is_declaration_head(...)`. |
| `kind in ("route", "test")` in `rename.py:295` | `if not pack.is_renameable_symbol(sym): return _preview_refusal("unknown_target")` (`ElixirPack` rejects `"route"`, `"test"`). |
| `b.module.startswith(".") and not b.module.startswith("..")` in `rename.py:247` | `pack.is_reexport_import(b.file, b.module)` (`PythonPack` overrides; prevents false positives on TS `./foo`). |
| Elixir prose in `mcp_server.py:210,230,249` & `checks.py:48-131` | Make core MCP descriptions language-neutral; move `*_CHECK` constants into their respective `zhao-pack-*` packages. |

---

## 5. Discovery, Fault Isolation, CLI & MCP Surface

### Entry-Point Loader (`src/zhao/packs/__init__.py`)
- `discover_packs()` scans `importlib.metadata.entry_points(group="zhao.packs")`
  sorted by `(ep.name, ep.value)` for deterministic order.
- Honors optional env filters:
  - `ZHAO_ENABLED_PACKS`: comma-separated allowlist of `language_id`s (empty =
    all discovered; `"none"` = zero packs, used by hermetic zero-pack tests).
  - `ZHAO_DISABLED_PACKS`: comma-separated blocklist of `language_id`s.
- **Fault isolation:** Any exception during `ep.load()` / instantiation,
  `api_version != PACK_API_VERSION`, duplicate `language_id`, or overlapping
  `extensions` with an already-registered pack is caught and recorded as a
  `PackLoadError(entry_point, error_code, detail)` in `pack_errors()`, never
  aborting server startup.
- Keep `register_pack(pack)`, `unregister_pack(language_id)`, and `_REGISTRY`
  in `zhao.packs` so existing in-process test fixtures stay source-compatible.

### Surface Additions (Additive to `surface: 1`)
- **`status` (MCP & `read.status`):** adds:
  - `"packs"`: sorted list of `{"language_id", "display_name", "pack_version", "extensions"}`.
  - `"pack_errors"`: list of `{"entry_point", "code", "message"}` (empty `[]` when clean).
- **CLI (`zhao`):**
  - `zhao packs list [--json]`: prints installed packs, versions, extensions,
    and any load errors (or `(no language packs installed)` with exit 0).
  - `zhao images refresh`: refreshes check images for installed packs; exits 0
    cleanly with an informational message when zero packs declare a `CheckSpec`.

---

## 6. Clean Core Import DAG (Closes #29)

```mermaid
flowchart TD
    PA["pack_api.py<br/>(pure types, ABC, AST helpers)"]
    PK["packs/__init__.py<br/>(discovery, registry, parse cache)"]
    GS["graph_store.py / graph.py<br/>(Schema, Graph, caches, Meta stamps)"]
    RS["resolve.py + resolve_modules.py<br/>(pure rule engine + pack dispatch)"]
    IX["indexer.py + bulk.py"]
    RD["read.py"]
    WR["write.py + write_ops.py + rename.py"]
    MCP["mcp_wire.py -> mcp_session.py -> mcp_surface.py -> mcp_server.py"]

    PA --> PK --> GS --> RS --> IX --> RD --> WR --> MCP
```

`graph` never imports `resolve` (re-export shims, if retained for legacy
callers, live at the top facade or lazy `__getattr__`, while internal core
modules import directly downward). Every `src/zhao/*.py` imports cleanly as the
first module in a fresh Python interpreter.
