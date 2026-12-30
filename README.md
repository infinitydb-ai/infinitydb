<p align="center">
  <img src="assets/logo.svg" width="420" alt="InfinityDB"/>
</p>

<h1 align="center">InfinityDB</h1>

<!-- mcp-name: io.github.infinitydb-ai/infinitydb -->

<p align="center"><b>Agent memory you can prove: what it stored, which source sentence it came from, and that a deletion actually happened — one SQLite file, zero runtime dependencies, no model call on the write or read path.</b></p>

<p align="center">
  <a href="https://github.com/infinitydb-ai/infinitydb/actions/workflows/tests.yml"><img src="https://github.com/infinitydb-ai/infinitydb/actions/workflows/tests.yml/badge.svg" alt="Tests"/></a>
  <a href="https://github.com/infinitydb-ai/infinitydb"><img src="https://img.shields.io/github/stars/infinitydb-ai/infinitydb?style=social" alt="GitHub Stars"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg" alt="License"/></a>
  <a href="https://pypi.org/project/infinitydb-ai/"><img src="https://img.shields.io/pypi/v/infinitydb-ai" alt="PyPI"/></a>
  <a href="https://www.npmjs.com/package/infinitydb"><img src="https://img.shields.io/npm/v/infinitydb" alt="NPM"/></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python"/>
  <img src="https://img.shields.io/badge/node-%3E%3D20.0-green" alt="Node"/>
</p>

<p align="center">
  MCP server (18 tools) · LangGraph store · SQLite or PostgreSQL + pgvector · per-fact SHA-256 provenance · offline erasure receipts
</p>

---

## The problem

Most memory layers call a model to decide what to remember, embed everything into an opaque vector pile, and send your transcripts to a vendor. That means a per-write bill, a network dependency, latency you cannot control, and no way to prove what was stored or deleted.

InfinityDB takes the other path. Facts are extracted by local rules, ranked by a lexical index with importance and time decay, and every fact carries a hash chain back to the exact source text. Nothing leaves the machine, and the default install has no third-party dependencies at all.

That same chain is what makes the store answerable to someone who does not trust you: an export that a third party can verify offline, and a deletion receipt that proves an erasure survives a backup restore. Both are checked with no key, no database and no access to your machine — [docs/AUDIT.md](docs/AUDIT.md), format in [docs/RECEIPT-SPEC.md](docs/RECEIPT-SPEC.md).

## Install

```bash
pip install infinitydb-ai
infinitydb doctor
```

> **The PyPI name is `infinitydb-ai`.** `pip install infinitydb` installs an unrelated project by a different author. The npm package is `infinitydb`.

## Watch memory change, then prove it

```bash
infinitydb replay
```

In-memory, no model call, no network. It writes two sessions, recalls what the
agent knows now and what it knew before the change, lists the contradictions it
detected (nothing is deleted), replays the stored history in event-time order,
and verifies the provenance of each answer against its source sentence. Exit
code 0 means every check held. `--json` or `--out report.json` gives a
shareable report with a deterministic `state_digest`.

## Prove the deletion story in one command

The claim that matters here is checkable, so check it before reading anything else:

```bash
pip install "infinitydb-ai[crypto]"
infinitydb-erase-demo
```

It stores facts for two people, backs the store up, erases one of them, restores
the backup over the live files, and shows the erased person is still gone — then
verifies the receipt in a subprocess where `cryptography` cannot be imported. Six
steps, no network, no key of yours. Exit code 0 means all six held.

## Give an agent memory in one command

InfinityDB is an MCP server first. Claude Code, Cursor, Windsurf and any MCP host get local long-term memory with no clone, no API key and no service to run.

```bash
infinitydb install --target all   # Cursor, Claude Code, Claude Desktop
```

`install` writes the absolute path of the interpreter that ran it, and backs up every config it touches. The host then exposes 18 tools, including `recall_memory` (scoped by session, entity, dual-clock point-in-time and token budget), `entity_graph`, `contradictions`, `verify_proof`, `audit_export`, `erase_with_receipt` and the consolidation set.

Or with `uvx`, no virtualenv to keep in sync:

```bash
claude mcp add infinitydb -- uvx --from infinitydb-ai infinitydb-mcp
```

Any other host needs one `mcpServers` entry: [docs/MCP_SERVER.md](docs/MCP_SERVER.md) has the copy-paste JSON and a `Stop`-hook that captures a transcript incrementally.

## Use it from Python

```python
from infinitydb import AgentMemory

mem = AgentMemory("agent_memory.db")
mem.add("User hates long answers and loves python. Project code is ABC123", user_id="sarah_c")
print(mem.search("project code?", user_id="sarah_c", limit=3))
# ['Project code is ABC123', 'User prefers concise answers', 'User loves python']
```

No key, no network, `dependencies = []`. The full L0–L6 engine is `InfinityDB("agent_memory.db")`; see [docs/API.md](docs/API.md).

An optional Rust unified engine (BM25 + SQ8 vectors + key-value state in one SQLite file) sits behind the same class: `InfinityDB("agent_memory.db", backend="rust")`, or `InfinityDBStore(db_path=..., backend="rust")` for LangGraph, or `INFINITYDB_BACKEND=rust infinitydb-mcp`. It covers the flat memory calls and refuses the graph features with a clear error; the Python engine stays the default and the fallback. Build with `cargo build --release` in `rust/infinity-engine`, or run `infinitydb-engine serve` for HTTP + MCP; see [docs/RUST_ENGINE.md](docs/RUST_ENGINE.md).

<p align="center">
  <img src="assets/demo.svg" alt="Terminal session: python -m infinitydb.demo prints ingest timings, answers three questions from extracted facts, then shows stored facts, proofs, backend and total recall time." width="820"/>
</p>

<p align="center"><sub>Generated from an actual run by <code>scripts/make_demo_svg.py</code> — no screenshot drift, and a test fails if it stops matching the demo.</sub></p>

**Coming from mem0?** Their export imports directly — no SDK, no emulation, no network:

```bash
infinitydb-migrate mem0-export.json --db memory.db --user alice --dry-run
```

## Measured, not asserted

Reproducible head-to-head harness, actual memory systems, public LoCoMo dataset, pinned versions, per-question raw output committed: [benchmarks/arena](benchmarks/arena/README.md).

Default row measured 2026-11-18 on one CPU-only host, all 10 conversations, 1,986 questions, top-10 retrieval, no LLM at write or read time (`benchmarks/arena/results/scores/summary.json`, commit `2572d08`). Comparator rows are from the 2026-11-10 run and were not rerun after the default changed (marked *):

| System | evidence recall@10 | answer in context | context tokens | ingest | search p50 |
| --- | --- | --- | --- | --- | --- |
| **InfinityDB** (default) | **0.8480** | **0.5935** | 1426 | **11.9 s** | **13.1 ms** |
| **InfinityDB**, `dense=` (local MiniLM fusion) * | 0.787 | 0.549 | **652** | 8.0 s | 29.0 ms |
| **InfinityDB**, `budget_tokens=320` * | 0.696 | 0.479 | 325 | 8.4 s | 10.8 ms |
| mem0 2.2.1 OSS (`infer=False`) * | 0.678 | 0.386 | **321** | 544.3 s | 152.1 ms |
| TencentDB Agent Memory 1.0.3, keyword/FTS mode (no LLM) * | 0.525 | — | — | — | — |
| Free BM25 + dense hybrid, RRF-fused * | 0.676 | 0.389 | **314** | 582.2 s | 151.9 ms |
| InfinityDB, atom-only ablation * | 0.498 | 0.355 | 329 | 7.9 s | 5.1 ms |

- Against mem0's no-LLM mode, the current default retrieves **+25% relative** more evidence and puts the gold answer in context **+54% relative** more often, at **~46× faster ingestion** and **~12× lower search latency** — with ~4.4× more context by default (1426 vs 321 words).
- The context gap is closable: `recall(..., budget_tokens=N)` packs into a word budget. In the earlier run, at mem0's ~320-word context, InfinityDB led on evidence recall (0.696 vs 0.678) and found the gold answer 30% more often (0.5019 vs 0.3864).
- Scoped recall holds in a crowded store (2026-11-18 run): pooling all ten conversations drops recall from 0.8480 to 0.733, and `session_id=` restores **0.8480** — identical to ten separate databases, at 40 ms p50 across a 10× larger corpus.

**Rust unified engine, head-to-head with the Python engine and a SQLite FTS5 + sqlite-vec baseline (synthetic, not LoCoMo).** Measured 2026-12-16 on one 4-vCPU Linux x86_64 host, 10 tenants, 32-dim hash vectors, 200 queries per mode per size, top-5; full table, earlier run, a negative result on the memory budget, and limits in [docs/RUST_ENGINE.md](docs/RUST_ENGINE.md#measured), raw JSON in `benchmarks/rust_head_to_head_results.json`. At 50,000 records, `RustInfinityDB` (embedded, `max_ram_mb=64`) ran lexical search at 17.2 ms p50 and hybrid search at 35.1 ms p50, with 81.7 MB embedded peak RSS; the HTTP server process peaked at 51.4 MB and served hybrid search at 36.2 ms p50. The Python engine ran lexical search at 81.2 ms p50 and hybrid at 79.1 ms p50 in 59.5 MB RSS. An external baseline (one SQLite file, FTS5 + `sqlite-vec` 0.1.9, `--include-external`) beat all InfinityDB systems at 50k p50 and footprint: lexical 15.4 ms, hybrid 16.1 ms, 36.5 MB RSS, 28.2 MB file, 2,615 writes/s; Rust kept the tighter p95/p99 tail (lexical p95 26.1 ms vs 55.1 ms, hybrid p99 49.1 ms vs 71.2 ms). The Python, embedded and HTTP rows are three implementations of this project; none of this is a vendor-memory-product or LoCoMo/LongMemEval accuracy claim.

**Recall & Quality — LongMemEval-S, all 500 questions, `k=10`, retrieval only.** Measured with `benchmarks/longmemeval_bench.py` on `longmemeval_s_cleaned.json` (sha256 `d6f21ea9…`), `budget_tokens=600`, no reader model and no judge; hits resolve through `l0_logs` provenance, not string matching. Full table, per-ability breakdown and the negative knowledge-update ordering result in [benchmarks/README.md](benchmarks/README.md#longmemeval), raw JSON in `benchmarks/longmemeval-s-results.json` and `benchmarks/longmemeval-s-lexical.json`. A separate `arena/longmemeval_probe.py` run (180 of 500 questions, `k=5`) reported session-level recall@5 **0.9333**, median context 534 words, median latency 15.16 ms.

| LongMemEval-S configuration | session-any@10 | session-all@10 | turn-any@10 | turn-all@10 | MRR | tokens/q | search p50 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| default lexical | 91.91% | 70.85% | 48.30% | 18.72% | 0.8789 | 563.5 | 13.3 ms |
| `rerank_top_k=8`, INT8 MiniLM | **95.74%** | **73.62%** | **51.91%** | **20.43%** | **0.9424** | 562.2 | 182.0 ms |

The reranker buys 3.83 points of session-any recall for 13.7× the search latency and no measurable token cost. Honest limit: on the 71 knowledge-update questions, the newest valid fact outranks the superseded one only 46.5% lexically and 59.7% with the reranker.

**What these numbers do not say:** one dataset, one host, no held-out split, no independent reproduction. Zep/Graphiti and Letta were not run (graph database plus credentials this environment does not have). TencentDB appears only in its documented keyword mode. `qa_f1` is 0 in every committed run because no reader model was available, so no answer-accuracy claim is made. Read [docs/POSITIONING.md](docs/POSITIONING.md) before quoting any number here.

## How it is structured

Seven layers, all inspectable, no opaque vector pile:

```
L0  raw logs        verbatim turns, offloaded from context
L1  atom facts      deterministic extraction + SQLite FTS5 index
L2  episode graph   causal and temporal edges, Mermaid export
L3  persona         identity profile with conflict resolution
L4  policies        tenant-scoped rules surfaced to the agent
L5  forgetting      Ebbinghaus decay with reinforcement
L6  proof chain     SHA-256 from every fact back to its source text
```

Extraction is rule-based and does not claim lossless semantic coverage. The
layers, and where each one is weak, are described in [docs/README.md](docs/README.md#the-l0l6-memory-pyramid).

## What no other memory layer gives you

A **portable, tamper-evident audit bundle**: every fact your agent remembered, with a proof hash, the digest of the passage it came from, and a hash chain over the whole record — exportable as JSON and verifiable offline by someone who does not trust you, on their machine, with no access to your database.

```python
from infinitydb import InfinityDB, audit

db = InfinityDB("memory.db")
bundle = audit.export_bundle(db, user_id="alice")
audit.verify_bundle(bundle, anchor=recorded_digest)   # proves it hasn't changed since
```

Anchor the digest somewhere the operator cannot rewrite — a git commit, an append-only log, an email to the client — and a later bundle that no longer matches proves the record was edited or deleted. `erase_with_receipt()` does the same for deletion requests: it erases a tenant and returns a receipt naming the pre-erasure digest and per-layer counts.

The guarantee is stated precisely, including its limit: an *anchored* bundle is edit- and deletion-evident; an unanchored one is self-consistent, and history rewritten before the first export is undetectable. Threat model and measured cost: [docs/AUDIT.md](docs/AUDIT.md).

## Built for production

| Surface | What ships |
|---|---|
| **Storage** | Dependency-free SQLite default; PostgreSQL 14+ with pgvector, tenant-scoped schemas, forced Row-Level Security. Measured parity: 87.97% SQLite vs 88.14% PostgreSQL recall. [docs/STORAGE.md](docs/STORAGE.md) |
| **Durability** | WAL journaling with `synchronous=FULL` on file-backed databases. [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
| **Tenancy** | Per-tenant files or schema-per-tenant; recall never crosses a scope. |
| **Sovereignty** | Optional `[crypto]` extra: AES-256-GCM per entity, crypto-shredding that survives a backup restore, Ed25519 write provenance, role ACLs. |
| **Migration** | mem0 exports, generic JSON, JSONL chat logs and plain text import with event times preserved and idempotent re-runs. [docs/MIGRATE.md](docs/MIGRATE.md) |
| **Format** | Versioned, verifiable on-disk format with read-without-Python tooling. [docs/FORMAT.md](docs/FORMAT.md) |
| **Interfaces** | 18-tool MCP server, LangGraph `BaseStore`, Python and TypeScript SDKs, REST server. [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md) |

## Verify it yourself

Every number on this page is reproducible offline, with no API key:

```bash
./scripts/verify.sh                  # tests, engine smoke, LoCoMo baseline, competitor readiness
infinitydb-evidence                  # PASS/FAIL on your machine, plus the project's known limits
infinitydb-evidence --with-arena     # recompute the benchmark table too
```

`infinitydb-evidence` exits non-zero when a check fails, and prints the known limits after the results — including the multi-hop result where plain retrieval beat our own mechanism. The claim inventory, ranked by what is weakest, is [docs/DILIGENCE.md](docs/DILIGENCE.md); the objections we cannot answer are [docs/OBJECTIONS.md](docs/OBJECTIONS.md).

## Documentation

| | |
|---|---|
| [API](docs/API.md) | Engine, `AgentMemory`, recall options, proofs |
| [MCP server](docs/MCP_SERVER.md) | Host config, scopes, transcript capture |
| [Integrations](docs/INTEGRATIONS.md) | LangGraph, LangChain, CrewAI, LlamaIndex, Vercel AI SDK |
| [Audit & provenance](docs/AUDIT.md) | Bundle format, threat model, erasure receipts |
| [Receipt spec](docs/RECEIPT-SPEC.md) | The erasure receipt format, normative, with a conformance suite |
| [Conformance](conformance/README.md) | Verify a receipt with no dependency on InfinityDB: one file, 17 vectors |
| [Deletion spec](docs/DELETION-SPEC.md) | Verifiable deletion protocol: ledger, reconciliation, receipt, conformance |
| [Technical paper](docs/PAPER.md) | GDPR and EU AI Act mapping, with stated limits |
| [Storage](docs/STORAGE.md) | SQLite and PostgreSQL backends, tenancy |
| [Deployment](docs/DEPLOYMENT.md) | Docker, Fly.io, REST endpoints, crypto mode |
| [Migration](docs/MIGRATE.md) | mem0 and chat-log import |
| [Format](docs/FORMAT.md) | The ten-year file contract |
| [Benchmarks](benchmarks/README.md) | Method, raw rows, negative results |
| [Roadmap](docs/ROADMAP.md) | Shipped, next, explicitly not planned |
| [Spec conformance](docs/SPEC_CONFORMANCE.md) | Every brief clause, including the unbuilt ones |

## Community

Contributions are welcome — read [CONTRIBUTING.md](CONTRIBUTING.md) first. Security issues go to [SECURITY.md](SECURITY.md), never a public issue. Support and commercial deployment questions: **team@infinitydb.ai**.

InfinityDB implements the [Open Agent Memory Specification (OAMS-1.0)](STANDARD.md).

## License

Apache License 2.0. See [LICENSE](LICENSE).

**Registries:** [PyPI](https://pypi.org/project/infinitydb-ai/) `infinitydb-ai` · [NPM](https://www.npmjs.com/package/infinitydb) `infinitydb` · [Smithery](https://smithery.ai/skills/diwakarsrd28/infinitydb) · [Hugging Face demo](https://huggingface.co/spaces/Diwakarsrd/infinitydb)
