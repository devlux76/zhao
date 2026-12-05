# Zhao v2 — Vector Search and the Trail (core)

Status: spec v1 · Restores the semantic layer to the v2 core and makes `trail`
its primary output. Supersedes D20 (vectors in Qdrant) and the v2 rewrite's
omission of any vector layer (`pack-plugin-split.md` §1.3).

## 0. Why this spec exists

**Zhao is Trailblazer plus AST editing.** Trailblazer (the predecessor
engine) indexes a repository so that a code model is *given the trail of the
task instead of being sent to find it*: vector search finds where the task
lands, a graph walk pulls in what that code touches, and the result is packed
under a token budget into the model's first prompt. Zhao adds structural,
transactional editing on top. Vector search was the first thing designed.

The written record lost that intent in steps:

| commit | where vectors lived |
|---|---|
| `236992a` (first design docs) | `sqlite-vec`, filed as an "optional extra" for `trail` rerank |
| `dca7b95` (v0.2) | Ladybug's native vector index: one engine for graph + FTS + vectors |
| `5e0a3bb` (D20) | Qdrant by default; Ladybug cut to graph + FTS |
| `c7a58bd` (v2 slice 1A) | nowhere: `qdrant-client` dropped as legacy baggage, no replacement |

Measured cost of the gap (2026-12-04, opencode bench, Qwen3.5-9B, patchmark
m01): with Zhao's name-only `search`, the model spent 21–192 steps reading
whole files and never reached the bug. The same bug's description, embedded
with EmbeddingGemma2 through oMLX, ranks the buggy function first.

## 1. Decisions

- **V1 — Vector search is a core capability.** It is not optional, not an
  extra, not a rerank. Every v2 build ships it. The only optional part is the
  *embedder endpoint*: with none configured, Zhao runs graph-only and says so
  (`embedding_status`), it never silently degrades a configured endpoint.
- **V2 — Ladybug holds the vectors by default.** Ladybug's `vector`
  extension gives an HNSW cosine index in the same database as the graph, so a
  vector hit *is* a graph node and one Cypher query can go from "nearest
  definitions" to "and what they call" (verified on ladybug 0.22.3:
  `CALL QUERY_VECTOR_INDEX(...) WITH node MATCH (node)-[:CALLS]->(t)`). This
  was the reason for choosing Ladybug. No new core dependency.
- **V3 — Storage is behind an interface.** `VectorStore` (§3) is the only way
  code touches vectors. Ladybug is the default; Qdrant may back the same
  interface later as opt-in scale-out (the original D5). Moving storage never
  removes the capability.
- **V4 — One vector per definition**, keyed by the `Symbol` id, embedding the
  definition's text under a short header (file, name_path, signature, names it
  calls). Re-embedded only when that text's hash changes.
- **V5 — `trail` is the primary semantic output** and follows Trailblazer
  (§5): vector seeds, graph walk, budgeted pack. Vectors *seed* the trail; they
  are not a rerank of a graph-only list.
- **V6 — The embedding contract stays fixed** ([embeddings.md](../embeddings.md)):
  EmbeddingGemma2, 768 dimensions, client-side task prompts, 8K token input.
  A wrong model or dimension is an `embedding_contract` error.

## 2. Embedder

`zhao.embedder` — stdlib HTTP (`urllib`), no new dependency.

- **Endpoint:** OpenAI-compatible `POST {base}/v1/embeddings` with
  `{"model", "input": [str, ...]}`. Configured by `ZHAO_EMBED_URL` and
  `ZHAO_EMBED_MODEL`, or the config file; states `local`, `hosted`, `none`.
- **Prompts are the client's job.** Servers add none (oMLX verified: "hello
  world" = 4 tokens). Documents: `title: {name_path} | text: {body}`. Queries:
  `task: code retrieval | query: {text}`.
- **Contract check** on first use and on `embedding_status`: response model id
  matches, every vector has 768 dims and unit norm (±1e-3). Failure raises
  `embedding_contract` and marks the endpoint unhealthy; nothing is written.
- **Truncation:** the client cuts document text to the contract's 8K tokens
  (approximated by characters until a tokenizer is wired); servers may accept
  far more (oMLX: 262,144) and must not be relied on.
- **Batching:** up to 32 inputs per request (`ZHAO_EMBED_BATCH` overrides the
  size when positive). The background sync keeps up to
  `ZHAO_EMBED_CONCURRENCY` requests in flight (default `max(1, cpu - 1)`),
  starting the next batch as each finishes; results are written by the sync
  thread only. Bounded retries with backoff on connection errors only.

Verified local endpoint: oMLX serves `mlx-community--embeddinggemma-2-4bit`
(multimodal checkpoint loaded through mlx-vlm; text embedding works; about
720 MB resident; loads on first request in about 1 s plus a one-time compile).

## 3. Storage

```python
class VectorStore(Protocol):
    def ensure(self, contract: str, dims: int) -> None: ...
    def upsert(self, contract: str, items: list[tuple[int, str, list[float]]]) -> None:
        """(symbol_id, text_hash, vector)."""
    def delete(self, contract: str, symbol_ids: list[int]) -> None: ...
    def stale(self, contract: str, hashes: dict[int, str]) -> list[int]:
        """Symbol ids whose stored hash differs or is missing."""
    def nearest(self, contract: str, vector: list[float], k: int) -> list[tuple[int, float]]:
        """(symbol_id, cosine distance), nearest first."""
```

Ladybug implementation (default):

- Node table `Embedding(symbol_id INT64 PRIMARY KEY, contract STRING,
  text_hash STRING, vec FLOAT[768])`, joined to `Symbol` by `symbol_id`.
  A separate table, not a `Symbol` column, so re-indexing a file does not throw
  away vectors whose text did not change, and graph-only stores stay small.
- Index `CREATE_VECTOR_INDEX('Embedding', 'embedding_vec', 'vec', metric := 'cosine')`.
- Load the extension exactly as FTS is loaded today (`LOAD`, then
  `INSTALL`+`LOAD` once). The extension is fetched from Ladybug's official
  extension repository on first use; offline installs need it pre-installed
  ([supply-chain.md](../supply-chain.md)).
- No schema version bump: the table and index are created if missing, so an
  existing v2 store gains them in place and fills them incrementally.
- Symbol ids include the definition's start byte, so an edit above a
  definition changes its id. `adopt` copies a stored vector with the same text
  hash before anything is sent to the embedder.

## 4. Indexing

- The indexer marks a symbol for embedding when its embed text hash is new.
  Embedding runs **after** the graph commit, in a background worker with one
  writer, so `activate_repo` and edits never wait on the embedder.
- A repo is usable immediately: graph and FTS work at once; vector seeds join
  as embedding catches up. `status` reports `embedded / total`.
- Deleted symbols delete their vectors in the same write as the graph change.

## 5. `trail`

`trail {task, budget=4000, files?, names?}` → a packed, ranked reading list
(Trailblazer §6.5):

1. **Seeds:** symbols in named files and names; identifier-shaped tokens found
   in the task text (`snake_case`, `camelCase`, `Mod.fun`, and the `in NAME`
   frame of a stack trace) resolved through FTS; then the `k` nearest
   definitions to the task by vector search. Bare prose words are not seeds,
   because fuzzy name matching would let them outrank the vector hits.
2. **Walk:** personalized PageRank from the seeds over resolved symbol→symbol
   `USES` edges (a `Ref` inside a caller's body pointing at the callee) within
   3 hops. File-level `IMPORTS` are not walked as separate edges, so a file
   that merely imports a module without referencing a definition is not
   reached. Each non-seed node is weighted by its similarity to the task and
   dropped below 0.25; unresolved edges count 0.5.
3. **Pack:** highest-ranked definitions in full (up to 60% of the budget), the
   next as signatures, never the same line twice, each as
   `path:start-end` + source. Budget in tokens (chars/4 until a tokenizer).

Returns `{trail: text, items: [{name_path, file, start, end, form, rank}],
seeds: {...}, embedded: {done, total}}`. With no embedder the seeds are
names-only and the result says so.

`search` becomes hybrid: FTS name hits and vector hits merged by reciprocal
rank fusion, each hit tagged with its source.

## 6. Delivery to the model

An MCP tool waits for the model to call it. Agent adapters (the opencode
plugin first) activate the session's repository automatically and inject the
trail for the user's request into the first prompt, so the model starts with
the code in front of it. Adapters own this; the core exposes `trail`.

## 7. Slices

1. Spec + doc corrections (this file; storage, design, roadmap, tool surface).
2. `zhao.embedder` with contract check; unit tests with a deterministic
   embedder; one live test against `ZHAO_EMBED_URL`.
3. `VectorStore` on Ladybug; schema v3; tests.
4. Background embedding in the indexer; `embedding_status`; `status` counts.
5. Hybrid `search`; `trail`; MCP wiring; tests on the patchmark fixture.
6. opencode plugin: auto-activate + trail injection.
