# Test Spec — Standalone Language-Pack Plugin Split (Issue #79)

Status: draft v1.0 · Author: Carbon · Tests implement
[pack-plugin-split.md](pack-plugin-split.md).
Red-first; hermetic (`tmp_path`, `monkeypatch`); all 812+ existing tests must
stay green across every phase.

---

## 1. Plugin Discovery & Fault Isolation — `tests/m3/test_pack_discovery.py`

| Case | Given | Then |
|---|---|---|
| Entry-point discovery | Mock `importlib.metadata.entry_points(group="zhao.packs")` returning 2 valid packs | Both registered in deterministic order; `supported_extensions()` is their union; `pack_errors()` is `[]` |
| Zero packs (`ZHAO_ENABLED_PACKS=none`) | Empty discovery / `ZHAO_ENABLED_PACKS="none"` | `supported_extensions() == frozenset()`; `activate_repo` + `index_repo` succeed with `files=0`; `status` includes `packs=[]`, `pack_errors=[]` |
| Allowlist & blocklist | `ZHAO_ENABLED_PACKS="python"` or `ZHAO_DISABLED_PACKS="elixir,go"` | Only permitted packs load; disabled extensions return `pack_for_path(...) is None` |
| Broken entry point import | Entry point raises `ImportError` or `RuntimeError` on load | Server/discovery does **not** raise; healthy packs remain usable; `pack_errors()` records `{entry_point, code: "load_failed", message}` |
| Incompatible `api_version` | Pack sets `api_version = 999` | Rejected without crash; `pack_errors()` records `code: "incompatible_api_version"` |
| Extension collision | Two packs both claim `".py"` | First sorted pack wins; second rejected with `code: "extension_conflict"` in `pack_errors()`; never silent overwrite |
| Core owns source cache | Minimal `BaseLanguagePack` subclass whose `parse()` does **not** call `remember_source` | `parse_source(pack, "x.toy", b"fn a() {}")` populates `cached_source(sha256)` automatically |
| Thread-safe `ThreadLocalParser` | 8 threads concurrently parsing 50 snippets via one `ThreadLocalParser` | Distinct per-thread `Parser` instances; zero parse corruption or crashes |
| CLI `zhao packs list` | 0 packs vs. workspace packs installed | Exit code 0; human + `--json` output matches `status()["packs"]` and `pack_errors` |

---

## 2. Core Language-Neutrality & Import-DAG Gate — `tests/m3/test_core_language_neutrality.py`

Replaces and strengthens `tests/m3/test_rename_pack_contract.py`:

| Check | Scope | Assertion |
|---|---|---|
| Zero pack implementations in core | `src/zhao/` (excluding `spike/` if not yet deleted) | No `python.py`, `typescript.py`, `go.py`, `elixir*.py`, `resolve_ts.py`, `elixir_modrename.py`, or `stamp.py` under `src/zhao/` |
| Zero `tree_sitter_<lang>` or `zhao_pack_<lang>` imports | AST `Import` / `ImportFrom` across all `src/zhao/**/*.py` | Core imports `tree_sitter`, never `tree_sitter_*` or `zhao_pack_*` |
| Zero language names or extensions in code & Cypher | All string constants (outside module/function docstrings) in `src/zhao/**/*.py` | None equal or contain Cypher literals for `"python"`, `"typescript"`, `"javascript"`, `"go"`, `"elixir"`, `".py"`, `".ts"`, `".tsx"`, `".go"`, `".ex"`, `".exs"`, `"__init__.py"`, `"elixir_extract"`, `"ts_suffix_analysis"` (except documented one-line legacy migration aliases if kept in a dedicated migration table) |
| Zero `getattr(pack, ...)` probes | AST `Call` walk across `src/zhao/**/*.py` | Zero `getattr(...)` calls whose target is `pack` or `pack_for_path(...)` |
| Strict `BaseLanguagePack` conformance | Every discovered pack in workspace | `isinstance(pack, BaseLanguagePack)` (or structural `mypy`/`pyright` protocol check) + every method callable with typed return shapes |
| Fresh-process import order (#29) | Every `.py` module in `src/zhao/` | Subprocess `python -c "import zhao.<mod>"` exits 0 for **every** module individually in alphabetical and reverse-alphabetical order |

---

## 3. Generic Per-Pack Store Versioning — `tests/m3/test_pack_store_stamps.py`

| Case | Given | Then |
|---|---|---|
| `extract_version` bump invalidates only that pack | Repo indexed with `python` (`extract_version="1"`) and `go` (`extract_version="1"`); reopen with `python.extract_version="2"` | Python `File.sha256` cleared and re-extracted on next `index_repo`; Go files skipped (`sha256` preserved); `Meta {k: "pack_extract:python"}` updated to `"2"` |
| Warm reopen with unchanged `extract_version` | Reopen same store with matching `extract_version` | Zero `File.sha256` resets; `index_repo` skips all files |
| `resolution_version` bump re-resolves only that pack | Repo indexed with `typescript` (`resolution_version="2"`) and `python`; bump `typescript.resolution_version="3"` | Stored TS `Ref`s re-resolved once on `index_repo`; Python `Ref`s untouched; cold `bulk_index` stamps `"3"` directly |
| Legacy `elixir_extract = "8"` migration | Store holding `Meta {k: "elixir_extract", v: "8"}` opened after split (`ElixirPack.extract_version == "8"`) | Migrates to `pack_extract:elixir = "8"` without wiping valid v8 hashes; older `"7"` store still clears Elixir hashes as required by existing migration tests |
| Legacy `ts_suffix_analysis = "1"` migration | Store holding `Meta {k: "ts_suffix_analysis", v: "1"}` | Recognized as satisfied for `resolution_version="2"`; unstamped legacy store still triggers the one-time TS ref repair (#44) |

---

## 4. Standalone Wheel & Zero-Pack E2E Smoke — `tests/m3/test_standalone_pack_wheels.py`

Run in CI (and locally via `pytest -m wheel_smoke` or dedicated CI step):

1. **Build wheels:** `uv build --package zhao` and `uv build --package zhao-pack-python` (plus TS, Go, Elixir).
2. **Wheel hygiene:**
   - `zhao-*.whl` contains **no** `zhao/spike/*`, **no** `zhao_pack_*`, and its `METADATA` `Requires-Dist` contains **no** `tree-sitter-*` grammar wheels and **no** `qdrant-client`.
3. **Zero-pack venv smoke:**
   - Create fresh `uv venv` outside repo; install **only** `zhao-*.whl`.
   - Run `zhao packs list --json` → `{"packs": [], "pack_errors": []}`.
   - Connect MCP stdio client to `zhao-mcp`: `status` → `packs: []`; `activate_repo` on a sample Python repo → `files: 0, symbols: 0`; `outline("app.py")` refuses cleanly without crashing.
4. **Dynamic plugin install smoke:**
   - Install `zhao_pack_python-*.whl` into the **same** venv.
   - Restart `zhao-mcp` → `status` lists `python` pack; `activate_repo` indexes `app.py`; `outline` → `inspect` → `replace_body(apply=False)` → `replace_body(apply=True)` → `undo(apply=True)` round-trips byte-identically.

---

## 5. Checklist of Existing Tests Importing Pack Internals

Builders moving modules into `packages/zhao-pack-*/` must update (or provide thin test-only re-exports for) these exact call sites:

1. `tests/m1/test_m14.py:418,444` — uses `zhao.packs._REGISTRY`; keep `_REGISTRY` / `register_pack` in `zhao.packs`.
2. `tests/m1/test_review_fixes.py:255` — imports `analyze_bindings` from `zhao.packs.python` → `zhao_pack_python.python`.
3. `tests/m1/test_pack_elixir.py:13,454` & `tests/m1/test_elixir_gen_dispatch.py:27,267` — imports `LOCAL_HOP`, `target_ids`, `_walk` from `zhao.packs.elixir*` → `zhao_pack_elixir.*`.
4. `tests/m3/test_body_status_migration.py:22,67`, `tests/m3/test_elixir_exunit.py:18`, `tests/m3/test_elixir_plug_guard.py:20` — imports `ELIXIR_EXTRACT_STAMP` / `invalidate_stale_elixir` from `zhao.stamp` → update to assert `ElixirPack.extract_version` and generic `Meta` stamp migration (note `test_body_status_migration.py:67` checks historic git archive commit, which remains valid).
5. `tests/test_check_images.py:5` & `tests/test_container_check.py:146,231` — imports `CheckSpec` (`zhao.pack_api`) and `PYTHON_CHECK` (`zhao_pack_python.checks`).
6. `eval/dogfood/tasks-m3.json:91` — references `src/zhao/packs/__init__.py` (`pack_for_path`); keep `pack_for_path` in `src/zhao/packs/__init__.py`.
7. `tests/test_rebrand.py:36-38` — asserts `tool.hatch.build.targets.wheel.packages == ["src/zhao"]`; keep `packages = ["src/zhao"]` in root `pyproject.toml` and use `exclude = ["src/zhao/spike"]` for wheel hygiene.
