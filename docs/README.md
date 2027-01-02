# InfinityDB documentation

Start here, then follow the one page that matches what you are doing.

## First five minutes

| | |
|---|---|
| [Trying it](../README.md) | Install, quickstart, MCP in one command |
| [API](API.md) | `InfinityDB`, `AgentMemory`, recall options, proofs |
| [MCP server](MCP_SERVER.md) | Claude Code, Cursor, Windsurf, transcript capture |
| [Integrations](INTEGRATIONS.md) | LangGraph, LangChain, CrewAI, LlamaIndex, Vercel AI SDK, REST |

## Trust and evidence

| | |
|---|---|
| [Positioning](POSITIONING.md) | Every public claim, and the claims that were retracted |
| [Diligence](DILIGENCE.md) | The full claim inventory, weakest first |
| [Objections](OBJECTIONS.md) | The questions this project cannot answer |
| [Benchmark integrity](BENCHMARK_INTEGRITY_AUDIT.md) | What was retracted and why |
| [Spec conformance](SPEC_CONFORMANCE.md) | Each brief clause, including the unbuilt ones |
| [Compliance mapping](COMPLIANCE.md) | EU AI Act Articles 12/19/26 and GDPR Article 17 mapped to the shipped primitives, with what is not covered |
| [Benchmarks](../benchmarks/README.md) | Method, raw rows, negative results |

## Running it

| | |
|---|---|
| [Deployment](DEPLOYMENT.md) | Durability, containers, Fly.io, crypto mode, health checks |
| [Storage](STORAGE.md) | SQLite and PostgreSQL + pgvector, tenancy, RLS |
| [Audit and erasure](AUDIT.md) | Bundle format, threat model, deletion receipts |
| [Deletion spec](DELETION-SPEC.md) | The deletion protocol and conformance suite index |
| [Erasure](ERASURE.md) | Erasure that survives a restore, and the remaining ledger limits |
| [Receipt spec](RECEIPT-SPEC.md) | The erasure receipt format, normative, pinned by a conformance test |
| [Conformance](../conformance/README.md) | An independent receipt verifier with no dependency on InfinityDB, 17 vectors, and the adversarial deletion suite |
| [Paper](PAPER.md) | Verifiable deletion mapped to GDPR and EU AI Act duties, with limits |
| [Patent disclosure](PATENT-DISCLOSURE.md) | Draft invention disclosure for the erasure and provenance mechanisms (not a filed patent) |
| [Adoption evidence](ADOPTION-EVIDENCE.md) | What proof a large company needs, and how to get it (no endorsements yet) |
| [Deletion challenge](CHALLENGE.md) | Public attack instructions and the results table (external attackers: 0) |
| [Warm-intro kit](INTROS.md) | Draft intro emails for lab, platform and M&A contacts (not sent) |
| [Dependencies](DEPENDENCIES.md) | Zero runtime dependencies in the default install, and the licence of every optional extra |
| [Attestation pack](ATTESTATION.md) | The one-event deliverable you hand an auditor, and what it refuses to claim |
| [Retention](RETENTION.md) | Forgetting as an approved plan: plan hash, hash-chained journal, and what it does not protect |
| [Migration](MIGRATE.md) | mem0 and chat-log import |
| [Format](FORMAT.md) | The on-disk contract and its upgrade path |

## Why it is built this way

| | |
|---|---|
| [Architecture](#the-l0l6-memory-pyramid) | The seven layers, below |
| [Competitive teardown](COMPETITIVE_TEARDOWN.md) | How mem0, Graphiti, Letta, Memobase and Cognee are built — read from their source |
| [Self-improvement log](SELF_IMPROVEMENT.md) | Every experiment, including the ones that failed |
| [Roadmap](ROADMAP.md) | Shipped, next, and explicitly not planned |

## The L0–L6 memory pyramid

Instead of an opaque vector pile, InfinityDB constructs a neurosymbolic hierarchy:

```
L0 RAW LOGS       -> Verbatim conversation & tool logs stored on disk/SQLite (offloaded from context)
L1 ATOM FACTS     -> Extracted atomic facts with SQLite FTS5 keyword index
L2 EPISODE GRAPH  -> Causal & temporal relationships ("X happened because Y") with Mermaid export
L3 PERSONA DNA    -> Dynamic user identity profile with automated conflict resolution
L4 POLICY ENGINE  -> Enterprise compliance rules, security policies, and tool SOPs
L5 FORGETTING     -> Ebbinghaus decay with reinforcement, plus a retention policy whose purge is plan-approved and journalled in a hash chain
L6 PROOF CHAIN    -> Cryptographic SHA-256 provenance linking every atom back to exact L0 raw text
```

The stored raw logs and extracted records are inspectable; extraction is
rule-based and does not guarantee lossless semantic coverage.

## Older material

`SPEC_CONFORMANCE.md` is the page to read before believing any performance
sentence in this repository. It tracks every clause of the project brief,
including the ones that are not built — the Rust core, the ONNX model bundle and
the background consolidation workers among them.

The repository's own single-engine harness (`benchmarks/reproducible.py`,
`benchmarks/update_tracking.py`) is a regression tool, not a comparison. It runs
synthetic workloads on one machine and exists to catch latency and
update-tracking regressions:

| Check | v1.0.0 | v1.1.0 |
|---|---|---|
| Update tracking: current answer ranked first (300 users, 1-4 moves each, 3,000 distractor facts) | 27% | 100% |
| Update tracking: outdated fact in top 3 | 75% | 0% |
| `benchmarks/reproducible.py` recall p50 / p95 | 9.1 / 12.4 ms | 1.2 / 1.9 ms |
| Recall p50, 30,000 facts, query with a rare term | 1,667 ms | 0.4 ms |

Those columns are the baseline recorded at v1.1.0; current output is checked by
`./scripts/verify.sh`. Limits: the update-tracking test only uses facts the
built-in rules can parse ("I live in X", "I moved to X"); free-text facts outside
those patterns are stored but not auto-superseded, and queries made only of very
common words still scan many rows (25 ms at 30,000 facts). Head-to-head results
against other engines are the LoCoMo table in the
[arena README](../benchmarks/arena/README.md), not this one.

If you use InfinityDB in research, please cite
`https://github.com/infinitydb-ai/infinitydb` ([CITATION.cff](../CITATION.cff)).
