# Zhao — Embeddings

Status: draft v0.2 · The semantic layer and the primary blade. Model contract,
setup flow, hosting, and stability policy. Business context: [product.md](product.md).

## 1. The model is a product constant

**EmbeddingGemma2 only.** Not "what's your embeddings endpoint?" but "do you
have EmbeddingGemma2?" The model is fixed product-wide because nothing else
works as well for this job (best-in-class code retrieval at its size, 8K context
that fits whole definitions, Matryoshka storage savings, Apache-2.0).

Contract: **EmbeddingGemma2, text-only (270M; vision/audio encoders omitted),
768-dim with MRL truncation (128/256/512/768), 8K context.** The interface is
**runtime-agnostic, model-fixed**: we know the model, dimensions, and prompts;
we only need an address.

Fixing the model keeps the contract stable across every deployment — one model,
one prompt scheme, one dimension set; exact vector parity (including quantized
runtimes) is a target verified at M5 conformance, not guaranteed by
construction. No per-model collections within a version, no silent hosted/local
divergence.

## 2. Three states

- **`hosted`** — our Cloudflare Workers AI endpoint serving `embeddinggemma-2`
  (the subscription blade).
- **`local`** — the user's own verified EmbeddingGemma2 endpoint.
- **`none`** — graph-only mode, **fully functional** structural editing;
  semantic features gracefully absent. This is the razor; it is never held
  hostage by a subscription.

## 3. Development & testing default

For development and testing we use the **dockerized embedder container** (vLLM /
Ollama / Model Runner serving EmbeddingGemma2) — even though a local
EmbeddingGemma2 instance already exists. This tests the real containerized user
path and avoids running up a hosted inference bill. The **Cloudflare hosted
endpoint is built near the end (M5)**, not early ([roadmap.md](roadmap.md)).
The dev compose stack includes the embedder container by default
([supply-chain.md](supply-chain.md)).

## 4. Setup flow

`zhao setup embeddings` (or the `setup_embeddings` tool):

1. **Auto-detect** common local endpoints — Ollama :11434, Model Runner :12434,
   TEI :8080, vLLM :8000 — for a served `embeddinggemma-2`. If found: "Found
   EmbeddingGemma2 here — use it?"
2. **If not found, the fork:** subscribe → subscription page; or "I'll set it up
   myself" → hosting guide (§6), then register the endpoint.
3. **Verify whatever endpoint is given** (§5). Trust but verify.

The subscription page explains why EmbeddingGemma2 is necessary, offers hosted
at ~$10/seat (placeholder), and lists self-setup options with a "come back and
register your endpoint" path. The funnel: free structural product → semantic
features need embeddings → subscription is zero-friction, self-host is
free-but-effort.

## 5. Provider interface & verification

Every hosting option speaks **OpenAI-compatible `/v1/embeddings`**, so the
provider layer is one HTTP client + per-backend setup helpers.

- **Client applies task prefixes.** We know the model, so our client prepends
  the model-card task prefixes (query vs document) itself — any bare runtime
  serving the raw model works, no dependence on server-side `prompt_name`.
  Hosted/local parity includes the prompts, not just the weights.
- **Endpoint verification:** served model id, probe embedding for dimensions +
  normalization, and **contract version**. Wrong model/version ⇒
  `embedding_contract` error, never silent degradation.

## 6. Hosting options (how to host the one model)

| Option | What | Best for | Caveat |
|---|---|---|---|
| Hosted subscription | Cloudflare Workers AI (`embeddinggemma-2`) | Catalog installs, zero setup | The blade; built M5 |
| Docker Model Runner | `ai/embeddinggemma-2` (official Docker artifact) | Docker Desktop users | Needs Model Runner; not plain `docker run` |
| vLLM container | `vllm/vllm-openai`, `serve google/embeddinggemma-2` | GPU owners | Heavier image; v2 confirmed, MRL control |
| Ollama | Assisted install, `embeddinggemma-2` in library | Existing Ollama users | General-purpose runner |

This menu is a **hosting choice, not a model choice**. We can generate the
compose snippet for the user.

## 7. Hosted service (M5)

Served via **Cloudflare Workers AI** running **`embeddinggemma-2`**
(`https://developers.cloudflare.com/workers-ai/models/embeddinggemma-2/`) behind
our **auth/metering/seat layer** (API keys, seat management, usage tracking —
which the local core deliberately lacks). Workers AI serves EmbeddingGemma2
(`@cf/google/embeddinggemma-2`, 768-dimensional); hosted/local vector parity is
a target to be measured at M5 conformance, not a numeric guarantee — no measured
similarity threshold is claimed here. Built as a separate workstream at M5 (or
stood up earlier as a dev endpoint when semantic work begins).

## 8. Stability policy: model change = major version

No "hot model dropped, swap tonight." A change of embedding model is a **full
major version change** with a **one-year dual-runway** to re-embed and switch
before forced upgrade.

- **User-facing rule:** minor/patch upgrades **never** touch vectors; a major
  upgrade means a new contract and a full year to migrate.
- **Vector collections in Qdrant, keyed by `(repo, contract-version)`**
  ([storage.md](storage.md)); during the runway, old + new coexist (the managed
  exception to single-model parity).
- **`reembed`** is a first-class resumable background operation; local users
  re-embed against their new endpoint, hosted users against ours.
- **Version negotiation** at the endpoint (§5); a v1 client hitting a v2-only
  endpoint gets a clear migration error.
- **Hosted serves both contracts for the full year** (a real hosting-cost
  commitment); at sunset the old contract stops being served with a clear
  migration error.
- **The razor is immortal:** forced upgrade affects the semantic layer only;
  `none` mode never breaks.
- **Self-hosters own their stack:** the clock bites via new-client contract
  requirements and hosted sunset — not a remote kill switch.

The contract is versioned, not a permanent vow: a future better model is a
deliberate product migration with a re-embed event, never a user choice.

## 9. Related

- [product.md](product.md) — the blade and the funnel.
- [storage.md](storage.md) — contract-versioned vector collections.
- [supply-chain.md](supply-chain.md) — embedder container, dev default.
- [tool-surface.md](tool-surface.md) — setup_embeddings / reembed / status.
- [roadmap.md](roadmap.md) — hosted service at M5.
