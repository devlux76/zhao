# Acceptance Test Spec — Zhao Clean Rewrite & Standalone Packs (Issue #79)

Status: v2.2 (Source of Truth) · Author: Carbon · Tests verify
[pack-plugin-split.md](pack-plugin-split.md) per Sol & Neon Reviews (#79, #80).
Legacy v1 store migrations and v1 internal module parity are explicitly **not**
release criteria; the gates below define release readiness.

---

## 1. Zero-Pack Free Core Suite — `tests/core/`

Runs in an environment with **zero `zhao-pack-*` plugins** and **zero
`tree-sitter-<lang>` grammar wheels** installed:

| Suite / Case | Given | Required Outcome |
|---|---|---|
| Cold boot & `status` | Fresh MCP stdio session on `zhao-mcp` | `status` returns `surface`, `repo: null`, `packs: []`, `pack_errors: []` |
| CLI `zhao packs list` | `zhao packs list` & `zhao packs list --json` | Exit 0; JSON returns `{"packs": [], "pack_errors": []}` |
| CLI `zhao images refresh` | Zero packs with `CheckSpec` | Exit 0 cleanly with informational message (no Docker error) |
| Repo activation (0 packs) | Repo with `.py`, `.md`, `.toml` files (git and non-git, relative & canonicalized paths) | `activate_repo` succeeds (`files: 0`, `symbols: 0`, `packs: []`) |
| Path containment | `outline`, `inspect`, `diagnostics`, `text_edit`, `undo` given `../outside` or symlink escape | Refuses `outside_active_root` with zero disk reads/writes outside root |
| Zero-pack `text_edit` & `undo` | `README.md` or `config.toml` (or unpacked `.py`) | Preview (`revision=None, apply=False`) returns `{ok, revision, diff, bytes_changed}` with pre-image SHA-256 and mutates nothing; `apply=True` pinned to that `revision` journals & writes atomically (refusing `stale_revision` on mismatch); `undo(apply=True)` restores byte-identically |
| Zero-pack multi-file `apply_batch` | 2 files edited in one transaction; plus 1 failing op case | Success commits under one `batch_id` & undoes atomically; failing op refuses entire batch with zero mutation |
| Actionable `unsupported_language` | `outline("app.py")`, `inspect`, `replace_body`, `insert_adjacent`, `delete`, `rename`, `diagnostics` with 0 packs | Structured refusal `code: "unsupported_language"` naming `.py` and indicating no language pack is installed |
| Missing file on disk | File removed before `text_edit` preview or apply | Structured `stale_revision` / `missing_file` refusal (never unhandled `FileNotFoundError`) |
| Journal & rollback resilience | Fault-inject `OSError` on `atomic_write` (single-file & mid-batch) and on rollback | Unlanded write removes its pending journal row so earlier valid `undo` still works; partial batch rolls back written files; failed rollback returns `rollback_failed` and preserves pre-images |
| Store version rebuild | Pre-populate store dir with `STORE_SCHEMA_VERSION = "1"` or corrupt bytes + valid journal | `activate_repo` quarantines & rebuilds graph store cleanly (`rebuilt` populated) while preserving SQLite undo journal |
| HTTP concurrency isolation | Two `asyncio.gather` HTTP sessions against same repo & distinct repos | Per-session active repo isolated; per-repo `RLock` prevents concurrent graph/cache races |
| Ephemeral stdio re-attachment (`#98`) | Separate short-lived `zhao-mcp` stdio subprocesses sharing one `ZHAO_STATE_DIR`, each spawned from a neutral CWD outside the repo: activate A in one, then unnamed `status`/`outline` in another, then activate B, then unnamed calls, then explicit `root=A` `replace_body` preview | Unnamed call after one activation serves A; after two activations returns `ambiguous_root` listing `[A, B]` while `status` lists both roots; explicit `root=A` serves `replace_body` without re-activation; a never-activated root refuses `no_active_repo`; `--http` unnamed calls still refuse `no_active_repo` |

---

## 2. Plugin Loader & Fault Isolation Suite — `tests/core/test_plugins.py`

| Case | Given | Required Outcome |
|---|---|---|
| Entry-point discovery | Mock `entry_points(group="zhao.packs")` with 2 valid `BaseLanguagePack` factories | Deterministic registration; `supported_extensions()` matches union; `pack_errors` empty |
| Env filtering | `ZHAO_ENABLED_PACKS="python"` / `"none"` and `ZHAO_DISABLED_PACKS="elixir"` | Only allowed packs active; `"none"` yields zero active packs |
| Broken plugin import/init | Entry point raises `ImportError` or `RuntimeError` | Caught into `pack_errors` (`code: "load_failed"`); server & healthy packs unaffected |
| `PACK_API_VERSION` mismatch | Pack declares `api_version = 99` | Rejected into `pack_errors` (`code: "incompatible_api_version"`) |
| Extension collision | Two packs claim `".py"` | First sorted pack wins; second recorded in `pack_errors` (`code: "extension_conflict"`) |
| Per-pack `extract_version` stamp | Bump SyntheticPack `extract_version` `"1"` → `"2"` on warm store | Only that pack's `File.sha256` rows clear and re-extract; other packs' files skip |
| Per-pack `resolution_version` stamp | Bump SyntheticPack `resolution_version` `"1"` → `"2"` on warm store | Stored `Ref`s for that pack re-resolve once; cold bulk index stamps `"2"` directly |
| `ThreadLocalParser` concurrency | 8 threads parsing concurrently through one `ThreadLocalParser` | Distinct per-thread `Parser` instances; zero parse races |

---

## 3. Static Architecture & Wheel-Hygiene Gates — `tests/core/test_architecture_gates.py`

1. **`zhao.sdk` purity:** AST import scan of `src/zhao/sdk.py` asserts imports
   come **only** from Python stdlib and `tree_sitter` (zero imports from any
   `zhao.*` module, `pytest`, `ladybug`, or `mcp`).
2. **Zero language marriage in `src/zhao/`:**
   - Zero `tree_sitter_*` or `zhao_pack_*` imports anywhere in `src/zhao/`.
   - Zero `getattr(pack, ...)` probes in `src/zhao/`.
   - Zero non-docstring string literals matching language ids (`"python"`,
     `"typescript"`, `"javascript"`, `"go"`, `"elixir"`), pack extensions
     (`".py"`, `".ts"`, `".tsx"`, `".go"`, `".ex"`, `".exs"`), or language
     filenames (`"__init__.py"`).
3. **Strict downward import DAG:** Subprocess `python -c "import zhao.<mod>"`
   exits 0 for every module in `src/zhao/` individually in forward and reverse
   alphabetical order.
4. **Core wheel inspection (`uv build`):**
   - `zhao-*.whl` `METADATA` `Requires-Dist` lists **only** `tree-sitter`,
     `ladybug`, `mcp`, `platformdirs` (zero `tree-sitter-*`, zero
     `qdrant-client`).
   - Wheel archive contains only `zhao/*` and `zhao-*.dist-info/*` (no `spike/`,
     no pack modules).

---

## 4. Release Slice E2E Gate (Separate Checkouts → Wheels → Live MCP)

This is the **primary release gate** for the rewrite:

1. **Isolated builds from separate checkouts:**
   - Build `zhao-*.whl` from the `zhao` core checkout.
   - From a **separate checkout** (no shared `uv` workspace or relative path
     imports), build `zhao_pack_python-*.whl` against `zhao-*.whl`.
2. **Phase 1 — Fresh Zero-Pack Install:**
   - Create a fresh `uv venv` outside all checkouts; install **only**
     `zhao-*.whl`.
   - Start `zhao-mcp` over stdio: verify `status` (`packs: []`), `text_edit`
     preview (capturing returned `revision` SHA-256) → apply with that `revision`
     pin → verify an intervening external edit causes a subsequent pinned
     `apply=True` to refuse `stale_revision` → `undo` on a config file, and
     `unsupported_language` refusal on `outline("pkg/core.py")`.
3. **Phase 2 — Install Reference Pack #1 (`zhao-pack-python`):**
   - Install `zhao_pack_python-*.whl` into the venv and connect MCP stdio:
     - `status` lists `python` (`extensions: [".py"]`, `pack_errors: []`).
     - `activate_repo` cold-indexes a multi-file Python fixture (`pkg/__init__.py`,
       `pkg/core.py`, `app.py`, plus an untracked non-gitignored `.py` file,
       while skipping gitignored `.py` files).
     - **Navigate & Resolve:** `outline` returns bounded `signature` headers;
       `where`, `uses`, `impact`, `search`, and `diagnostics` match 100%
       precision / 100% recall on the resolution corpus (zero false positives on
       local shadow & ambiguous multi-candidate).
     - **Address (`inspect`):** returns `revision` + bounded `signature` + exact
       symbol `body` slice; unchanged `replace_body` round-trip produces
       `bytes_changed == 0`.
     - **Structural Edits:** `replace_body`, `insert_adjacent` (+ `collision`
       guard), and `delete` (`has_callers` refusal on live symbol + clean delete
       on unreferenced symbol) pass preview-is-a-promise and I1 byte fidelity.
     - **Cross-file `rename` (inert comments/docstrings vs. runtime-dispatch
       strings):**
       - Rewrites definition + callers + import source names (preserving aliases).
       - Validates `new_name` via `pack.is_valid_identifier` (refusing reserved
         keywords such as `"def"` / `"return"`).
       - **Inert mention fixture:** when `old_name` appears outside resolved
         sites **only** inside a `# comment` or module/def docstring,
         `rename(..., strict=True)` **succeeds** (`is_non_code_span == True`).
       - **Runtime-dispatch string fixture:** when `old_name` appears inside an
         ordinary string literal (e.g. `getattr(obj, "old_name")` or
         `HANDLERS["old_name"]`), `is_non_code_span` returns `False` and
         `rename(..., strict=True)` **refuses `scope_uncertain`** with zero
         mutation.
     - **Undo & Graph Identity:** `undo(batch_id=..., apply=True)` restores
       every file byte-identically and leaves a Ladybug graph identical to a
       fresh cold index of the restored repo.

---

## 5. Second-Pack SDK Freeze Gate (`zhao-pack-elixir`, Separate Checkout)

Before `PACK_API_VERSION = 1` is declared frozen, build `zhao-pack-elixir` from
its own separate checkout against `zhao-*.whl` and pass over live MCP:

1. **Indexed-module resolution (`uses_indexed_modules = True`):** resolves
   `defmodule` definitions living in non-conventional file paths; refuses
   ambiguously duplicated modules (0-FP).
2. **Arity & bare-name addressing:** `where("note")` finds `Keeper/note/2`;
   `uses("Keeper/note/2")` reports callers and excludes `def` clause heads
   (`is_declaration_head`).
3. **Multi-clause & peer-line write guards:** `replace_body` refuses
   `ambiguous_target` on multi-clause `BODY_AMBIGUOUS` and `empty_body` on
   `BODY_EMPTY`; `delete` refuses shared single-line statements
   (`delete_line_has_peers`).
4. **Elixir rename, identifier & dynamic-atom contracts:** `route` / `test`
   kinds refuse via `is_renameable_symbol`; trailing `?`/`!` identifiers
   (`valid?`, `save!`) pass `is_valid_identifier` while reserved Elixir words
   (`fn`, `end`, `do`) refuse; `Keeper/note/2` → `record` preserves `/2` via
   `rename_identifier` / `renamed_name_path`; inert `# note` / `@doc` mentions
   pass `strict=True` while runtime dispatch atoms/strings (`apply(Keeper,
   :note, args)` or `"note"`) refuse `scope_uncertain`; `defmodule` rename
   triggers whole-corpus `extra_rename_uncertainty(RenameContext)` with zero
   Elixir logic in `zhao` core.

### Shared Pack Conformance Harness (`zhao.sdk_testing`)
Ship `src/zhao/sdk_testing.py` (`zhao.sdk_testing`, keeping `src/zhao/sdk.py`
strictly `pytest`-free) so **every** standalone pack repository (`python`,
`elixir`, `typescript`, `go`, `java`, …) runs the same contract checks in <5 s:
- Valid `BaseLanguagePack` metadata & `api_version == PACK_API_VERSION`.
- Tolerant `parse` & `extract` on malformed/truncated bytes (fuzz/property gate).
- Cold bulk vs. incremental per-file graph shape identity.
- 8-thread concurrent `parse` + `extract` + `analyze` stress check.
