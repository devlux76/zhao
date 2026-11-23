# Glyphon — Design

Status: draft v0.2 · The hub document. Start here, then follow the links.

## 1. What Glyphon is

A standalone, local **structural code-editing engine** for LLM agents, exposed
as one MCP server. It gives a model a navigable, addressable view of a
repository's syntax trees and code graph, accepts edits expressed as ordinary
code snippets aimed at structural addresses, applies them as byte-precise
splices, and validates the result before anything touches disk.

One sentence: **the code graph becomes editable.**

Glyphon is an engine, not a harness: it has no agent loop, no model, no
conversation. Thin per-harness adapters connect it to any agent. The product
shape and business model live in [product.md](product.md).

## 2. Core thesis

**Structure for addressing, text for content.**

- The model never speaks AST. It writes ordinary code, which frontier models
  are already fluent in.
- The engine speaks AST. It resolves structural addresses (symbol name-paths,
  node ranges), splices bytes at node boundaries, re-parses, and validates.
- The tree is an **addressing and validation layer over source text**, not a
  replacement storage format. No serialize/deserialize round trip, no custom
  tokenizer, no model training.

Three explicit rejections:

| Rejected approach | Why |
|---|---|
| AST-tokenized model (new vocab + training) | Pretrained weights don't transfer across a vocab swap; compression unproven and often negative; identifier normalization destroys semantic signal. |
| AST as storage (model edits serialized tree, engine exports) | Full-tree context ~4x source tokens; round-trip loses comments/formatting; node surgery is out-of-distribution for models. |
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
└──────────┘        read side             write side            engine             engine
```

Navigate is retrieval-first (outline before body, zoom on demand). Address is
stable (name-paths survive edits; handles are revision-tagged). Edit is
transactional. Validate guarantees syntax by construction; behavior is gated by
the repo's own check command. Mechanics: [edit-engine.md](edit-engine.md).

## 4. Goals and non-goals

### Goals (v1)
1. Standalone Python engine; one MCP server; zero required host services
   (storage embedded). See [architecture.md](architecture.md).
2. Read surface: outline, inspect, where, uses, impact, structural search over
   a persistent, incrementally updated cross-file graph. [tool-surface.md](tool-surface.md).
3. Write surface: replace_body, rename (graph-checked, cross-file),
   insert_adjacent, delete, text escape hatch — transactional, validated.
4. Byte-identical preservation outside edit ranges. [edit-engine.md](edit-engine.md).
5. Fixed embedding model contract (EmbeddingGemma2) with hosted subscription
   and self-host paths. [embeddings.md](embeddings.md).
6. Supply-chain-hardened, Nix-built, Docker-distributed. [supply-chain.md](supply-chain.md).
7. Language packs: Python and TypeScript/JavaScript first. [language-packs.md](language-packs.md).
8. Measurable wins vs text search/replace. [evaluation.md](evaluation.md).

### Non-goals (v1)
- No model training, fine-tuning, or custom tokenizers. Ever.
- No AST-as-storage or code regeneration/reformatting.
- No IDE or editor UI; no agent loop. Glyphon is a server other agents drive.
- No semantic correctness guarantee beyond the configured check gate.
- No user choice of embedding model (the model is a product constant).
- No multi-user team server in the core (a later paid layer; [product.md](product.md)).
- No required LSP dependency (optional enrichment; [language-packs.md](language-packs.md)).

## 5. Invariants and policies

**Invariants** are correctness laws — never configurable, property-tested
([evaluation.md](evaluation.md)):

- **I1 — Byte preservation.** An applied edit changes only bytes inside its
  declared splice ranges; everything else is byte-identical.
- **I2 — No silent ambiguity.** An address resolving to 0 or >1 candidates is
  an error listing candidates. The engine never guesses.
- **I3 — Revision honesty.** Reads carry a revision; writes cite it; stale
  writes are rejected with re-resolution hints.
- **I4 — All-or-nothing.** A batch applies fully or not at all, across files.
- **I5 — Parse-or-reject.** No write reaches disk unless every touched file
  parses clean (no ERROR/MISSING nodes).
- **I6 — Index freshness.** A query reflects current content or explicitly
  reports staleness; never silently wrong.

**Policies** trade safety for autonomy — configurable per repo/deployment
([tool-surface.md](tool-surface.md), [edit-engine.md](edit-engine.md)):

- **P1 — Preview default.** Mutation tools default to dry-run; configurable for
  trusted autonomous workflows.
- **P2 — Strict rename.** Refuse apply while any affected site is
  scope-uncertain; configurable to apply-with-warnings.
- **P3 — No auto-format.** The engine never reformats outside splice ranges
  (this is I1 in spirit; the repo's own formatter runs via the check gate).

## 6. Methods carried over (clean-room)

Reimplemented from documented concepts; no code reused. Requirements, not
attributions:

1. Retrieval-first exploration (candidates before raw text search).
2. Ranked, budgeted trails (a reading list under a token budget, not a dump).
3. Graph queries as primitives: where / uses / impact (breadth-first, bounded).
4. Incremental indexing that stays current.
5. Design-section nodes linkable to the code they govern.
6. Isolated task runs with check gates; the caller's tree is never mutated
   without explicit apply.

## 7. Prior art

| System | What it proves | What Glyphon takes / does differently |
|---|---|---|
| Serena (MCP, LSP) | Symbol-level agent editing works; name-path identity survives edits. | Tool-surface shape + name-path identity. Differ: persistent cross-file graph, no required LSP, impact-gated writes. |
| ast-grep + MCP wrappers | Tree-sitter structural search/rewrite, formatting preservation, dry-run gating. | Byte-splice mechanics + preview-before-apply. Differ: graph-aware addressing, cross-file transactions. |
| PICARD / Synchromesh | Validity enforceable at decode time without retraining. | Validates the no-training thesis; Glyphon enforces at apply time (parse-or-reject), model-agnostic. |
| JetBrains MPS | Projectional (structure-first) editing is workable. | The LLM is the projectional editor; the tool schema is the UX. |
| TokDrift (arXiv:2510.14972) | Subword tokenization misaligns with grammar. | Motivation: structural addressing removes surface-form fragility at the edit boundary. |

**The gap none fill:** a persistent cross-file code graph fused with the write
surface, distributed as a supply-chain-hardened container, with a fixed
embedding contract. See [decisions.md](decisions.md).

## 8. Glossary

- **Symbol** — a named, addressable definition; identified by a name-path.
- **Name-path** — slash-delimited qualified name, e.g. `Class/method`.
- **Structural path** — child-index path to an unnamed node, e.g. `body[3]/else_clause`.
- **Handle** — opaque, revision-tagged reference to a resolved node.
- **Revision** — content hash of a file at read time.
- **Splice** — a byte-range replacement in a file's UTF-8 text.
- **Batch / transaction** — splices across files, validated and applied atomically.
- **Check gate** — repo-configured command verifying behavior after apply.
- **Language pack** — per-language adapter ([language-packs.md](language-packs.md)).
- **Model contract** — the fixed embedding model + dimensions + prompts, versioned ([embeddings.md](embeddings.md)).
- **Razor / blade** — free core / paid subscription ([product.md](product.md)).
