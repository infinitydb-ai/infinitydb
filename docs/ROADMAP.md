# Roadmap

Current release: **1.7.0** ([PyPI](https://pypi.org/project/infinitydb-ai/) · [npm](https://www.npmjs.com/package/infinitydb)).
What is actually built is tracked clause by clause in
[SPEC_CONFORMANCE.md](SPEC_CONFORMANCE.md), including the items that are not
built. This page records intent, not delivery.

## Shipped

**1.6.0** — the ten-year file: versioned on-disk format contract, per-tenant
files, hybrid logical clock ordering, verifiable format upgrade, and a merger
that preserves proofs across two stores. Crypto-shredding that survives a backup
restore. Deterministic consolidation scheduler, `[crypto]` vault, stdlib MCP
over SSE.

**1.5.0** — dual-clock bi-temporality, typed causal edges, replayable procedures,
epistemic reinforcement, and the four sprint-4 MCP tools (`infinitydb_add_procedure`,
`infinitydb_reinforce`, `infinitydb_link_atoms`, `infinitydb_as_of`).

**1.4.x** — dense fusion over turn windows (`index_dense(...)` then
`recall(..., dense=(embedder, model, weight))`, opt-in), typed relation edges,
scoped recall that holds in a pooled multi-tenant store, typed supersession with
`as_of` recall, opt-in relative-date normalisation, and the LoCoMo arena with
per-question raw output.

**1.3** — typed relation edges written at ingest (`relations()`,
`entity_graph`), deterministic contradiction detection with a supersession audit
(`contradictions()`), model-backed extraction module (`openai_extractor` /
`ollama_extractor`), persona compaction, MCP server, fast replay probe.

**1.2** — scoped recall (`session_id` / `entities`), caller-supplied extraction
hook, incremental transcript capture, LongMemEval and scoped-recall probes.

**1.0** — the open-source L0–L6 engine, SQLite WAL mode, Python and Node.js
SDKs, local dashboard, benchmark suite.

## Next

- **PostgreSQL + pgvector adapter hardening** for very large stores beyond the
  measured 100k-atom run.
- **Published framework distributions** — `langchain-infinitydb` and a
  LlamaIndex package, so the adapters in `examples/` stop requiring a clone.
  See [INTEGRATIONS.md](INTEGRATIONS.md).
- **Redis caching tier** for shared deployments.

## With a key

`python -m infinitydb.extraction --check` validates the extraction backend, then
`add(..., extractor=openai_extractor())` (or `ollama_extractor()` for a free
local model) turns turns into model-written facts.

The hook is shipped, tested and **measured — and the measurement is negative**:
on one LoCoMo conversation (419 turns, 758 facts, 150 questions), model-written
facts cost **16.7 points** of evidence recall@10 (89.33% → 72.67%, 0 gains / 25
losses, p=6e-8), and 24 of the 25 losses are displacement — the evidence is
still in the store, just ranked below 10. The obvious repair was measured too:
facts indexed in their own channel and fused back to their turns brings 21 of
the 25 losses back and earns 3 real gains, but still lands 4.7 points under the
default (p=0.09), and no fuse weight beats it. Off by default, and
[the arm](../benchmarks/README.md#hybrid-extraction-arm-the-one-arm-that-needs-a-key)
says why. Point `--base-url` at any OpenAI-compatible endpoint (Groq, Ollama, vLLM).

## Not planned

- A hosted cloud tier while the engine is local-first. The waitlist directory
  describes the interest, not a shipped product.
- A "world's best" ranking claim. Every published comparison is scoped to the
  systems that could be run offline on one host.
- Read-time graph expansion for multi-hop questions. Closed on 2026-12-17:
  every bridge selector tested (Null, All, Predicate, Broad, Subject) lost to
  plain retrieval at equal context slots — best arm 0.5167 vs 0.5714 on the 281
  multi-hop questions where bridges fire (benchmarks/arena/bridge_probe.py,
  subject selector, witnesses appended; Phase 2g). The typed graph still ships as
  an explicit query surface (`relations`, `entity_graph`), and
  `recall_with_bridges` stays opt-in for inspection. It is not a default and is
  not recommended for recall quality. Single-hop (0.92) and assembly-depth
  chunking (0.5952 multi-hop at top_k=10) remain the shipped path.

## Cloud (waitlist)

Hosted multi-tenant managed clusters with SSO, RBAC and SOC 2 are described on
the waitlist page: [waitlist/README.md](../waitlist/README.md). Nothing there is
available today.
