# Glyphon — Design

Status: draft v0.1 · Owner: project lead · All code greenfield Python.

## 1. What Glyphon is

Glyphon is a standalone, local code-editing harness for LLM agents. It gives a
model a **navigable, addressable view of a repository's syntax trees and code
graph**, accepts edits expressed as ordinary code snippets aimed at structural
addresses, applies them as byte-precise splices, and validates the result before
anything touches disk.

One sentence: **the code graph becomes editable.**

## 2. Core thesis

**Structure for addressing, text for content.**

- The model never speaks AST. It writes ordinary code, which frontier models
  are already fluent in.
- The harness speaks AST. It resolves structural addresses (symbol name-paths,
  node ranges), splices bytes at node boundaries, re-parses, and validates.
- The tree is an **addressing and validation layer over source text**, not a
  replacement storage format. There is no serialize/deserialize round trip, no
  custom tokenizer, no model training.

Three explicit rejections (each was considered and dropped):

| Rejected approach | Why |
|---|---|
| AST-tokenized model (new vocab + training) | Pretrained weights don't transfer across a vocab swap; compression is unproven and often negative; identifier normalization destroys semantic signal. |
| AST as storage (model edits serialized tree, harness exports) | Full-tree context is ~4x source token count; round-trip loses comments/formatting; node surgery is out-of-distribution for models. |
| Pure text search/replace (status quo) | Fragile matching, line-number drift, no structural awareness, no cross-file safety. |

## 3. The loop

```
 navigate            address             edit                validate            gate
┌──────────┐      ┌────────────┐      ┌────────────┐      ┌──────────────┐    ┌──────────┐
│ outline  │ ───▶ │ name-path  │ ───▶ │ code       │ ───▶ │ re-parse     │───▶│ compile/ │
│ inspect  │      │ or node    │      │ snippet at │      │ ERROR scan   │    │ test cmd │
│ where    │      │ handle +   │      │ address    │      │ scope checks │    │ (config) │
│ uses     │      │ revision   │      │ (batch)    │      │              │    │          │
│ impact   │      └────────────┘      └────────────┘      └──────────────┘    └──────────┘
└──────────┘        read side             write side            harness            harness
```

- **Navigate** is retrieval-first: outline before body, zoom on demand. The
  model is given the trail to the change, not sent to find it.
- **Address** is stable: name-paths survive edits; opaque handles are tagged
  with a content revision and rejected when stale.
- **Edit** is transactional: batches are all-or-nothing, dry-run by default.
- **Validate** guarantees syntax by construction (parse-or-reject); behavior
  is gated by the repo's own check command. "Provably correct" is honestly
  scoped: syntax yes, semantics via tests.

## 4. Goals and non-goals

### Goals (v1)
1. Standalone Python package; no external services required to run.
2. Read surface: outline, inspect, where, uses, impact, structural search —
   over a persistent, incrementally updated cross-file code graph.
3. Write surface: replace_body, rename (graph-checked, cross-file),
   insert_adjacent, delete, text escape hatch — transactional, validated.
4. Byte-identical preservation of everything outside edit ranges (comments,
   formatting, whitespace).
5. Agent interfaces: MCP (stdio) first, local HTTP JSON API second.
6. Language packs: Python and TypeScript/JavaScript first; adapter interface
   for more.
7. Measurable wins vs text search/replace: edit-apply failure rate, context
   token cost, end-to-end task success (see evaluation.md).

### Non-goals (v1)
- No model training, fine-tuning, or custom tokenizers. Ever, in this product.
- No AST-as-storage or code regeneration/reformatting.
- No IDE, no editor UI. Glyphon is a harness other agents drive.
- No semantic correctness guarantee beyond the configured check gate.
- No multi-user server, auth, or cloud component in v1 (local, single-user).
- No LSP dependency in core (optional enrichment later; tree-sitter is the
  source of truth so the product works without language servers running).

## 5. Prior art and differentiation

| System | What it proves | What Glyphon takes / does differently |
|---|---|---|
| Serena (MCP, LSP-backed) | Symbol-level agent editing works; name-path identity survives edits. | Take the tool-surface shape and name-path identity. Differ: persistent cross-file graph (not per-query LSP), no language-server dependency, impact-gated writes. |
| ast-grep + MCP wrappers | Tree-sitter structural search/rewrite with formatting preservation and dry-run gating is practical. | Take byte-splice mechanics and preview-before-apply. Differ: graph-aware addressing and cross-file transactions, not per-file patterns. |
| PICARD / Synchromesh | Validity can be enforced at decode time without retraining. | Validates the no-training thesis. Glyphon enforces validity at *apply* time instead (parse-or-reject), which is simpler and model-agnostic. |
| JetBrains MPS (projectional editing) | Editing structure directly is a decades-old, workable paradigm. | The LLM is the projectional editor; the tool schema is the UX. |
| TokDrift (arXiv:2510.14972) | Subword tokenization misaligns with grammar; formatting/naming changes shift model behavior. | Motivation: structural addressing removes the model's exposure to surface-form fragility at the edit boundary. |

**The gap none of them fill:** a persistent, incrementally indexed cross-file
code graph fused with the write surface. Rename knows every caller; delete
reports every dependent; a replacement ships with its impact list. Retrieval
and mutation share one index.

## 6. Methods carried over (reimplemented, clean-room)

These methods come from prior internal tooling; only the ideas are reused, no
code. They are requirements, not attributions:

1. **Retrieval-first exploration.** Semantic/graph candidates before raw text
   search; read cited ranges before relying on them.
2. **Ranked, budgeted trails.** For a task, produce a ranked reading list
   (definitions + design sections) under a token budget, instead of dumping
   files. Deterministic graph signals first; optional embedding rerank later.
3. **Graph queries as primitives.** `where` (declarations), `uses` (callers,
   with kind), `impact` (breadth-first users-of-users, depth-bounded).
4. **Incremental indexing.** The index stays current as files change; queries
   never silently serve stale structure.
5. **Design-section nodes.** Documentation sections are indexed as graph nodes
   linkable to the code they govern, so a task trail can include the applicable
   design rules.
6. **Isolated task runs with check gates.** Edits land in an isolated checkout;
   a configured check command decides verified vs unverified; the caller's
   working tree is never mutated without explicit apply.

## 7. Invariants

These are testable product laws (see evaluation.md):

- **I1 — Byte preservation.** Any applied edit changes only the bytes inside
  its declared splice ranges. Everything else is byte-identical.
- **I2 — No silent ambiguity.** An address resolving to 0 or >1 candidates is
  an error listing candidates. The harness never guesses.
- **I3 — Revision honesty.** Every read response carries a revision; every
  write must cite it. Stale writes are rejected with re-resolution hints.
- **I4 — All-or-nothing.** A batch applies fully or not at all, across files.
- **I5 — Parse-or-reject.** No write reaches disk unless the resulting file
  parses clean (no ERROR/MISSING nodes) in every touched file.
- **I6 — Preview default.** Mutation tools default to dry-run; apply is an
  explicit parameter.
- **I7 — Index freshness.** A query result reflects the current file content
  or explicitly reports staleness; never silently wrong.

## 8. Document map

| Doc | Contents |
|---|---|
| [architecture.md](architecture.md) | Components, graph schema, indexer, language adapters, servers, storage, dependencies. |
| [tool-surface.md](tool-surface.md) | The agent-facing API: read/write tools, schemas, error taxonomy, worked session. |
| [edit-engine.md](edit-engine.md) | Addressing/identity, resolution, splices, transactions, validation, reconciliation, undo. |
| [evaluation.md](evaluation.md) | Hypotheses, benchmarks, baselines, metrics, acceptance gates. |
| [roadmap.md](roadmap.md) | Milestones, risks, licensing/commercialization, packaging, open decisions. |

## 9. Glossary

- **Symbol** — a named, addressable definition (function, class, method,
  module-level variable, type). Identified by a name-path.
- **Name-path** — slash-delimited qualified name, e.g. `pkg.module/Class/method`.
- **Structural path** — child-index path from a file root to an unnamed node
  (statement, expression), e.g. `body[3]/else_clause/return`.
- **Handle** — opaque, revision-tagged reference to a resolved node.
- **Revision** — content hash of a file (or repo snapshot) at read time.
- **Splice** — a byte-range replacement in a file's UTF-8 text.
- **Batch / transaction** — a set of splices across files, validated and
  applied atomically.
- **Check gate** — repo-configured command (tests, typecheck, compile) run
  after apply to verify behavior.
- **Language pack** — per-language adapter: extraction queries, scope model,
  import resolution, indentation conventions, default check command.
