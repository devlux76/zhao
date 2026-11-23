# Glyphon — Architecture

Status: draft v0.1 · Companion to [design.md](design.md).

## 1. Components

```
                        ┌─────────────────────────────────────────────┐
                        │              Agent interfaces               │
                        │   MCP server (stdio)   ·   HTTP JSON (loopback) │
                        └───────────────┬─────────────────────────────┘
                                        │ tool calls
                        ┌───────────────▼─────────────────────────────┐
                        │              Tool surface                   │
                        │   read tools            write tools         │
                        └───────┬───────────────────────┬─────────────┘
                                │                       │
                ┌───────────────▼──────────┐   ┌────────▼─────────────┐
                │      Query engine        │   │     Edit engine      │
                │ where/uses/impact/trail  │   │ resolve → splice →   │
                │ outline/inspect/search   │   │ validate → apply     │
                └───────────────┬──────────┘   └────────┬─────────────┘
                                │                       │
                ┌───────────────▼───────────────────────▼─────────────┐
                │                 Graph store (SQLite)                │
                │   files · symbols · refs · design_nodes · revisions │
                └───────────────▲─────────────────────────────────────┘
                                │ upsert
                ┌───────────────┴─────────────────────────────────────┐
                │                    Indexer                          │
                │   walk → hash → parse → extract → store (incremental)│
                └───────────────▲─────────────────────────────────────┘
                                │ trees
                ┌───────────────┴─────────────────────────────────────┐
                │        Parser pool  +  Language packs               │
                │   tree-sitter parsers, per-language adapters        │
                └─────────────────────────────────────────────────────┘
```

Everything runs in one Python process. SQLite is the only storage. No network
services, no language servers, no GPU. Optional extras (embedding rerank, LSP
enrichment) are plugins that degrade gracefully when absent.

## 2. Runtime and dependencies

- Python ≥ 3.12. Async server layer; sync core (parsing/indexing are CPU-bound
  and run in a worker thread/process pool).
- Core dependencies (all permissive-licensed, audit gate in roadmap.md):

| Dep | Role | License |
|---|---|---|
| `tree-sitter` (py-tree-sitter) | parsing, incremental reparse, queries | MIT |
| `tree-sitter-language-pack` (or per-language grammar wheels) | grammars | MIT; verify each grammar |
| `mcp` (official Python SDK) | MCP stdio server | MIT |
| `fastapi` + `uvicorn` (or stdlib fallback) | loopback HTTP API | MIT / BSD |
| `platformdirs` | XDG state paths | BSD |
| stdlib `sqlite3` (WAL, FTS5) | graph store, identifier search | PSF |

- Optional extras: `sqlite-vec` + a local embedding model for trail rerank;
  LSP client for diagnostics enrichment. Neither is required for any core
  invariant.

## 3. Storage layout

State lives under `$XDG_STATE_HOME/glyphon/` (platformdirs resolves per-OS):

```
glyphon/
  repos/<repo-id>/          # repo-id = hash of canonical repo root path
    graph.db                # SQLite: graph + revisions + undo journal
    config.toml             # resolved repo config snapshot
  config.toml               # global defaults
```

The repo itself gets an optional `glyphon.toml` (committed by the user):

```toml
[languages]
include = ["python", "typescript"]

[check]
command = "pytest -x -q"        # the check gate; empty = syntax-only
timeout_s = 300

[index]
respect_gitignore = true
extra_ignore = ["vendor/**"]

[edits]
indent = "auto"                 # auto | "4sp" | "2sp" | "tab"
```

## 4. Graph schema (SQLite, sketch)

```sql
CREATE TABLE files (
  path        TEXT PRIMARY KEY,      -- repo-relative, POSIX separators
  lang        TEXT NOT NULL,
  sha256      TEXT NOT NULL,         -- content revision
  mtime_ns    INTEGER NOT NULL,
  indexed_at  INTEGER NOT NULL
);

CREATE TABLE symbols (
  id          INTEGER PRIMARY KEY,
  file        TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
  name_path   TEXT NOT NULL,         -- 'Class/method', module-qualified at query time
  kind        TEXT NOT NULL,         -- function | method | class | variable | type | module
  start_byte  INTEGER NOT NULL,
  end_byte    INTEGER NOT NULL,
  body_start  INTEGER,               -- body range for replace_body
  body_end    INTEGER,
  sig_hash    TEXT,                  -- signature fingerprint for change detection
  UNIQUE(file, name_path, kind)
);

CREATE TABLE refs (
  id          INTEGER PRIMARY KEY,
  file        TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
  from_symbol INTEGER REFERENCES symbols(id) ON DELETE SET NULL,
  target_name TEXT NOT NULL,         -- as written; resolved lazily
  resolved_to INTEGER REFERENCES symbols(id) ON DELETE SET NULL,
  kind        TEXT NOT NULL,         -- call | read | write | import | inherit | decorator
  start_byte  INTEGER NOT NULL,
  end_byte    INTEGER NOT NULL
);

CREATE TABLE design_nodes (
  id          INTEGER PRIMARY KEY,
  doc_path    TEXT NOT NULL,
  section     TEXT NOT NULL,         -- heading path
  body        TEXT NOT NULL,
  governs     TEXT                   -- JSON list of name-path globs
);

CREATE TABLE undo_journal (
  seq         INTEGER PRIMARY KEY,
  batch_id    TEXT NOT NULL,
  applied_at  INTEGER NOT NULL,
  payload     BLOB NOT NULL          -- per-file pre-image bytes + splice log
);

CREATE VIRTUAL TABLE symbols_fts USING fts5(name_path, content=symbols);
```

Resolution (`refs.resolved_to`) is computed by the language pack's scope model
and cached; unresolved refs are kept, not dropped — they surface in `uses`
with a `resolved: false` flag so the agent knows the graph's limits.

## 5. Indexer

Pipeline per file: **walk → hash → parse → extract → store**.

- Walk: `git ls-files` when available (respects .gitignore), else directory
  walk with ignore rules. Never indexes build artifacts by default.
- Hash: sha256 of content. Unchanged hash ⇒ skip entirely (incremental).
- Parse: tree-sitter via the parser pool; trees cached per (path, revision).
- Extract: language-pack queries yield symbols (with body ranges) and refs.
- Store: single SQLite transaction per file; file row upsert cascades old
  symbols/refs. Cross-file resolution runs as a deferred pass over dirty
  files' import edges.
- Freshness: every query checks file hashes for the files it touches; a stale
  file is re-indexed synchronously before answering (I7). A background watcher
  (optional) pre-warms but is never required for correctness.
- Design nodes: markdown headings extracted from `docs/` (configurable);
  `govern`s links parsed from an explicit convention (e.g. a `governs:` line).

## 6. Language pack contract

Each pack implements:

```python
class LanguagePack(Protocol):
    name: str
    extensions: list[str]
    def symbol_queries(self) -> str: ...        # tree-sitter query: definitions + body fields
    def ref_queries(self) -> str: ...           # tree-sitter query: references + kinds
    def scope_model(self) -> ScopeModel: ...    # name resolution rules (LEGB, block scope, ...)
    def resolve_import(self, ref, graph) -> list[SymbolId]: ...
    def indent_unit(self, source: bytes) -> str: ...
    def default_check(self) -> str | None: ...  # e.g. "pytest -x -q", "tsc --noEmit"
    def rename_rules(self) -> RenameRules: ...  # what may be renamed safely, shadowing policy
```

v1 packs: **Python**, **TypeScript/JavaScript** (one pack, two grammars).
Scope model v1 is conservative: same-file lexical scope + import-graph
resolution; anything uncertain is reported, and `rename` degrades to
preview-only with an explicit uncertainty list rather than guessing (I2).

## 7. Query engine

- `where(name)` — FTS + exact match on symbols; returns name-path, kind, file,
  range, revision.
- `uses(name)` — refs resolved to the symbol, grouped by kind, each with
  containing symbol and range. Includes `resolved: false` matches separately.
- `impact(name, depth=3, budget)` — BFS over users-of-users, breadth-first,
  deduplicated, capped by depth and node budget; returns layers, not a dump.
- `outline(path)` — top-level symbols + one nesting level, signatures only,
  no bodies. Token-budgeted (default ~1500 tokens, configurable).
- `inspect(target)` — full body + signature + docstring + immediate parent
  context for one resolved target.
- `search(pattern, lang)` — structural search. v1 exposes tree-sitter query
  syntax directly plus a metavariable convenience mode (`def $F($$$): $$$`).
- `trail(task, budget)` *(M3)* — ranked reading list: graph proximity +
  identifier overlap + design-node links; deterministic scoring first,
  optional embedding rerank as an extra.

All read responses carry `revision` (per-file sha256) and byte ranges so the
agent can cite locations precisely.

## 8. Edit engine (summary)

Full mechanics in [edit-engine.md](edit-engine.md). Pipeline:

```
resolve addresses → build splices → overlap/UTF-8 checks → apply to buffers
→ re-parse each touched file → ERROR/MISSING scan → structural checks
→ (dry-run: return diff + report) | (apply: atomic write + journal)
→ optional check gate → report
```

Cross-file batches (e.g. rename) validate every touched file before any file
is written; multi-file apply uses a write-ahead journal for rollback (I4).

## 9. Servers

- **MCP stdio** (primary): official Python SDK; tool list mirrors
  tool-surface.md exactly. Works with any MCP-capable agent harness.
- **HTTP JSON** (secondary): loopback-only, bearer token from a state-dir
  file; same tool semantics, for non-MCP clients and scripting.
- One active repo per server instance (`activate_repo` tool / `--repo` flag).
  Multi-repo is a later milestone, not v1.
- Concurrency: reads are concurrent (WAL); writes serialize per repo behind a
  lock; the indexer shares the lock for store transactions. A write in flight
  blocks re-indexing of its files until commit.

## 10. Failure model

- Parser crash on a file ⇒ that file is marked `unindexed`, queries report it
  explicitly; the rest of the repo stays usable.
- Check gate failure ⇒ edits remain applied (they passed syntax) but the
  report is `check_failed` with output; `undo` reverts the batch.
- Stale revision ⇒ reject with the current revision and re-resolved candidate
  addresses (I3).
- Ambiguous address ⇒ reject with candidate list (I2).
- No partial writes, ever: atomic temp-file + rename per file, journal across
  files (I4).
