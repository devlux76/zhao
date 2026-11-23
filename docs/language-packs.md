# Glyphon — Language Packs

Status: draft v0.2 · Per-language adapters. Pack interface used by the indexer
([storage.md](storage.md)) and edit engine ([edit-engine.md](edit-engine.md)).

## 1. Pack contract

```python
class LanguagePack(Protocol):
    name: str
    extensions: list[str]
    def symbol_queries(self) -> str: ...        # tree-sitter query: definitions + body fields
    def ref_queries(self) -> str: ...           # tree-sitter query: references + kinds
    def scope_model(self) -> ScopeModel: ...    # name resolution rules
    def resolve_import(self, ref, repo) -> list[SymbolId]: ...
    def indent_unit(self, source: bytes) -> str: ...
    def default_check(self) -> str | None: ...  # e.g. "pytest -x -q", "tsc --noEmit"
    def rename_rules(self) -> RenameRules: ...  # safe-rename policy, shadowing
```

tree-sitter is the source of truth for structure and addressing. The scope
model resolves references; everything uncertain is reported, never guessed (I2).

## 2. v1 packs

- **Python** — LEGB scope; import-graph resolution; decorators outside body
  range; docstrings inside body are content. Default check `pytest -x -q`.
- **TypeScript / JavaScript** — one pack, two grammars; block scope; module
  resolution; re-exports flagged. Default check `tsc --noEmit`.

Scope model v1 is conservative: same-file lexical scope + import-graph
resolution. Anything uncertain is surfaced (`resolved: false`, or
`scope_uncertain` for rename), and strict rename (policy P2) degrades to
preview-only with an explicit uncertainty list rather than guessing.

## 3. Optional LSP resolution backend (M3+)

The weakest joint in a tree-sitter-only design is rename/scope accuracy in
dynamic languages. The fix is **not** LSP-first (that kills the zero-service
story). Instead, LSP is an **optional backend behind `scope_model()` /
`resolve_import()`**:

- No language server present ⇒ tree-sitter fallback (core invariant: zero
  required services).
- Server present ⇒ LSP-grade resolution and rename accuracy.

Accuracy becomes a spectrum, not a ceiling. The LSP client is an optional extra
that degrades gracefully; the core never imports it. This upgrades the earlier
"diagnostics enrichment" idea to a resolution/rename backend
([decisions.md](decisions.md) D14).

## 4. Rename rules and uncertainty

Per-pack `RenameRules` declare what may be renamed safely and how shadowing is
handled. Cross-file rename ([edit-engine.md](edit-engine.md)) uses resolved
`uses` sites; dynamic dispatch, `getattr`, re-exports, and monkeypatching are
flagged uncertain. Strict mode refuses apply while any affected file has
uncertain sites; non-strict applies with explicit warnings. String literals and
comments are not refs and are not auto-renamed (listed informationally).

## 5. Adding a pack

A new language is a new pack implementing the contract plus a fixture corpus
for the resolution-accuracy gate ([evaluation.md](evaluation.md), M1). Go, Rust,
Java are candidates post-v1 ([roadmap.md](roadmap.md)).

## 6. Related

- [storage.md](storage.md) — extraction queries feed the graph.
- [edit-engine.md](edit-engine.md) — resolution, rename, scope checks.
- [tool-surface.md](tool-surface.md) — `where`/`uses`/`rename` semantics.
- [decisions.md](decisions.md) — D14 (optional LSP backend).
