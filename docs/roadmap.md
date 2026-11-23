# Glyphon — Roadmap & Commercialization

Status: draft v0.1.

## 1. Milestones

### M0 — Read side (the graph works)
- Repo skeleton, packaging, config, state dir.
- Parser pool + Python and TS language packs (extraction queries, body ranges).
- SQLite graph store + incremental indexer + freshness checks.
- Tools: `outline`, `inspect`, `where`, `uses`, `impact`, `search`,
  `diagnostics`, `activate_repo`, `status`.
- Exit: evaluation.md M0 gate (fixture-repo resolution accuracy, B4/B5).

### M1 — Single-file write side (the thesis lands)
- Edit engine: resolution, handles/revisions, splices, indentation
  normalization, transactions, journal/undo.
- Tools: `replace_body`, `insert_adjacent`, `delete`, `text_edit`,
  `apply_batch` (single-file), validation pipeline.
- Exit: B1 <1% apply failure, zero fidelity violations; B4 green.

### M2 — Cross-file + agent interfaces
- Graph-checked `rename`, cross-file transactions, scope-uncertainty policy.
- MCP stdio server + loopback HTTP API; surface versioning.
- Exit: M2 gate (missed-caller zero on fixtures, B2 token win, parity tests).

### M3 — Trails, task runs, published evidence
- `trail` (deterministic ranking; optional embedding rerank extra).
- Design-node indexing (`governs` links).
- Isolated-checkout task-run mode with check gates (the full loop).
- B3 evaluation + public methodology/report.
- Exit: M3 gate; second language pack hardened.

### M4 — Product
- Packaging: `pip/uv install glyphon`, single-command MCP setup; standalone
  binary evaluation (PyInstaller/Nuitka) for non-Python users.
- Docs site, quickstarts per agent harness, CHANGELOG + surface versioning.
- Optional extras: LSP diagnostics enrichment, more language packs
  (Go, Rust, Java), multi-repo sessions.
- Commercial layer decision (below).

## 2. Risks and mitigations

| Risk | Severity | Mitigation |
|---|---|---|
| Scope analysis accuracy (dynamic languages) | high | Conservative resolution + explicit `unresolved`/`scope_uncertain`; strict-mode refusal; never silent wrong renames. Measure resolution accuracy per pack (M0 gate). |
| Grammar coverage gaps (exotic syntax) | med | tree-sitter ERROR-node reporting; `text_edit` escape hatch always available; per-pack fixture corpora. |
| Agents mis-use the surface (skip navigation, force apply) | med | Tool descriptions encode the loop; refusals are actionable; eval B3 measures real agent behavior, not just engine correctness. |
| Token overhead of previews/reports | med | Budgeted responses, compact diffs, cursor pagination; B2 tracks it. |
| Rename semantics differ per language (re-exports, monkeypatching) | high | Per-pack rename rules; uncertain-site policy; document limits honestly per language. |
| Index staleness under external edits | med | Hash re-verification at query and apply time (I7); watcher is an optimization only. |
| License contamination from prior-art code | high | Clean-room rule: no code copied from any prior internal tooling or Aider-derived sources; concepts only. Dependency license audit gate before any release. |

## 3. Licensing & commercialization

- **Own code:** public domain (operator decision, IP counsel). All code is
  AI-generated; no copyright is claimed and no license file is applied.
  Business model: give the product away; sell support or adopt SaaS.
  Note: third-party dependency licenses still apply to the dependencies
  themselves regardless of our code's status — the audit gate below stands.
- **Dependencies:** core deps are MIT/BSD/PSF (architecture.md §2). Audit gate:
  CI check that every runtime dependency (including each tree-sitter grammar)
  is permissive; no GPL/AGPL in the core distribution. Optional extras are
  isolated so their licenses never infect the core.
- **Clean-room provenance:** methods are reimplemented from documented
  concepts; no source copied from internal Elixir tooling or its
  Aider-derived portions. Keep a PROVENANCE.md noting the rule and the
  public prior art consulted (Serena, ast-grep, tree-sitter docs, papers).
- **Benchmarks/fixtures:** permissive-licensed repos only; no private code
  shipped (evaluation.md §5).
- **Name:** "Glyphon" is locked; IP clearance completed by the operator.

## 4. Packaging & distribution

- Python ≥ 3.12; `uv`-friendly; `pip install glyphon` → `glyphon mcp` /
  `glyphon serve` / `glyphon index` CLI entry points.
- Zero required services; SQLite embedded; grammars bundled via wheels.
- MCP config snippets published for major agent harnesses.
- Semver; tool-surface version independent of package version (surface: 1).
- Telemetry: none by default; any future analytics opt-in and documented.

## 5. Decisions and open questions

Decided: name (Glyphon, IP cleared); licensing (public domain, no license
file; support/SaaS business model).

Open:

1. **First language pair:** Python + TS assumed; confirm or swap (C? Go?).
2. **HTTP server dep:** FastAPI+uvicorn vs stdlib-only (fewer deps, more code).
3. **Embedding extra:** local model choice for trail rerank (deferred to M3;
   must run CPU-only, no service).
4. **Task-run isolation:** git worktrees (requires git) vs copy-based
   isolation (works anywhere) — lean worktrees with copy fallback.
