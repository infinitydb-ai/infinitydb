# Spec conformance

The project brief describes a Rust core with PyO3/NAPI bindings, ONNX models, HNSW,
background consolidation workers and a bi-temporal graph. This page maps each of those
requirements onto the code that exists in this repository **today**, with the file that
implements it and the measurement that backs the claim. Where something is not built,
it says so — a spec is a target, not a description, and the difference is the only
useful thing this document can contain.

Status vocabulary: **present** (works and is measured), **partial** (a working subset,
with the gap named), **absent** (not implemented).

| Requirement | Status | Where it lives / what is missing |
|---|---|---|
| Rust core, single binary + embedded library | **absent** | The only Rust in the repo is `alpha-v2/rust/infinitydb-core/src/lib.rs`: dependency-free score-fusion primitives (about 40 lines). There is no Rust storage engine, no PyO3, no NAPI-RS. The shipped engine is Python on SQLite. |
| Python binding | **present** | The engine *is* Python (`infinitydb/core/engine.py`), not a binding over something else. |
| TypeScript binding | **partial** | `infinitydb-js` is a client SDK over the Python/REST surface, not a native NAPI-RS module. |
| Embedded disk + memory store | **present** | SQLite in WAL mode, `:memory:` supported (`InfinityDB(":memory:")`), no server process required. |
| Multi-tenancy `org_id`/`user_id`/`agent_id`/`session_id` | **partial** | `user_id` (required scope on every table and query) and `session_id` exist and are enforced. `org_id` and `agent_id` do not exist as columns; tenants nesting and per-agent scoping would need a migration. |
| Turn-level provenance log | **present** | `l0_logs` stores every raw turn with `session_id` and `ts`; `l6_proof` is a SHA-256 hash chain over evidence, and `get_proof`/`audit_verify` verify it (`tests/test_audit.py`). |
| Zero-LLM ingestion | **present** | The write path never calls a model or the network: rule-based extraction plus deterministic state diffing in `_add` / `_extract`. |
| Sub-5 ms P99 write | **present, measured** | 3.53 / 3.76 / 3.77 ms P99 across three runs, 2,000 facts, 10 tenants (`benchmarks/latency_targets.py`). |
| Sub-100M ONNX models (embeddings + NER) | **absent** | `pyproject.toml` has `dependencies = []` and no ONNX runtime. Extraction is regex/rule based, and dense vectors are opt-in through a caller-supplied embedder (`index_dense`). This is *why* writes are fast; it is also why the engine has no semantic similarity by default. |
| Async "dreaming" workers (dedupe, summarize, consolidate) | **partial** | `InfinityDB.consolidate()` is a synchronous, deterministic consolidation pass: it folds duplicate atoms into a canonical one with an evidence count and merged L0 pointers, promotes repeated facts to slower-decaying semantic memories, and cold-archives single mentions below a retention floor. It can also be scheduled: `InfinityDB(auto_consolidate_every=N, auto_consolidate_tau=…)` keeps a per-user write counter in SQLite (``l1_write_counts``) and runs a pass on every Nth `add()`, resuming after a reopen because the counter lives in the database. That is an in-process trigger — still no thread, no daemon and no scheduler process. There is no summariser and no extraction of procedures from transcripts — a procedure is stored only when code calls `add_procedure()` explicitly — and the pass is SQLite-only. Correction stays explicit and synchronous (`supersede_fact`, `correct_fact`). Measured below. |
| L5 retention policy (declarative forgetting) | **present** | `infinitydb/core/policy.py` + `InfinityDB.retain(rules, dry_run=True)`: a policy is data (`{"rules": [...]}`), each rule filtering on `category`, `epistemic`, `older_than_days`, `newer_than_days`, `importance_below` and `single_mention_only`, with `action="purge"` or `action="keep"` (an exemption that wins). Dry run is the default and prints the same plan it would execute, so a policy is reviewable before it deletes. A purge removes the atom, its L6 proof, its consolidation state and its entity edges, and the L0 row only when the purge took its last atom; one row per atom lands in `l5_retention_log` with the rule name and the fact's SHA-256 — the journal is the audit trail, not a copy. `verified` and superseded atoms are skipped unless the rule opts in, because the first is the engine's own confidence signal and the second is what `as_of` recall reads. Not crypto-shredding: a restore of an older file returns the rows, so restore-survival remains `ErasureAttestor`'s job. The run itself is auditable rather than merely logged: `plan_hash` covers the policy digest, the scope and the sorted `(rule, atom_id)` selections and excludes the clock, so a dry run and an apply produce the same hash, and `expected_plan_hash` makes an apply refuse — before writing — when the selections changed since approval. Journal rows are hash-chained (`entry_hash` over the row body plus `prev_hash`), and `verify_retention_journal()` recomputes every link and names the first edited or reordered line; a truncated tail is invisible from inside the file and is what publishing the head is for. SQLite only, CLI `infinitydb retain` (`--apply`, `--expect-plan`, `--verify`, `--journal`), no MCP tool yet, 17 tests (`tests/test_retention.py`), docs in [RETENTION.md](RETENTION.md). |
| Bi-temporal facts: `valid_at` + `recorded_at` | **present** | `l1_atoms` carries both clocks as columns: `ts`/`valid_from` are event time, `valid_to` closes the interval when a fact is superseded (NULL = still current), and `recorded_at` is transaction time — wall clock by default, settable as `add(..., recorded_at=…)` for imports so a late load cannot claim it knew a fact earlier than it did. `recall(query, as_of=T, recorded_before=R)` answers the two different questions separately (what was true at T, and what the store had learned by R), and `atom_interval(atom_id)` returns all four values. Databases created before this change migrate in place on open: columns are `ALTER`ed in, `valid_from`/`recorded_at` are backfilled from `ts` rather than invented, and the relation table is rebuilt to widen its `CHECK`. `valid_at` remains a name this API does not use. |
| Supersede without deleting audit history | **present** | `l1_atom_relations` with `relation='supersedes'`; superseded atoms stay queryable via `as_of` and are excluded from current recall by a `NOT EXISTS` clause scoped to `relation='supersedes'` (`tests/test_v110_temporal.py`, `tests/test_graph.py`). The `alpha-v2` interval guards are now in the core `supersede_fact()`: it refuses to close an interval twice, refuses a supersession timestamped before the superseded fact's `valid_from` or the replacement's, and keeps the existing cycle and cross-tenant checks. |
| Typed causal edges | **present** | `l1_atom_relations` accepts `supersedes`, `caused_by`, `part_of` and `requires_skill` (SQLite `CHECK` and the PostgreSQL schema agree). `link_facts(src, dst, relation)` writes one, `edges_of(atom_id)` reads every edge touching an atom in both directions, and `recall(..., expand_relations=True)` adds at most one hop from the three best results — max four edges each, five additions, each scored just below the memory that reached it. Off by default, because every graph signal measured on LoCoMo so far hurt recall at equal slots. Writing an edge never touches either atom or its L6 proof. |
| Procedural atoms | **present (no extraction)** | `add_procedure(trigger_pattern, steps, user_id)` stores an ordered step list beside a normal L1 atom — category `procedure`, an L0 log row and a verifiable L6 proof, so it inherits supersession, decay and provenance — in `l1_procedures` with `success_count`. `procedures(trigger, user_id)` returns active ones best-success first with token-overlap matching, and `recall(layout="zones")` routes them to Zone 1 (static) with the other slow-changing truths. No model is called; nothing yet infers a procedure from a transcript, which is the gap. |
| Epistemic status + outcome reinforcement | **present** | `l1_atoms.epistemic` is `asserted` (default) / `inferred` / `verified`. `reinforce(atom_id, success)` sets `verified` on success and `inferred` on failure, bumps a procedure's `success_count`, and appends to `l1_outcomes`; it never rewrites `fact`, `source_id` or `l6_proof`, so `get_proof()` still verifies afterwards (asserted by test). `inferred` memories decay faster — their L5 stability is multiplied by 0.4 in `recall()` — so an unconfirmed inference ages out before an assertion does. This is outcome-keyed, not retrieval-keyed: it is only as good as the labels the caller supplies, and no harness here supplies them yet. |
| HNSW dense index | **partial** | In `alpha-v2` only (optional `hnswlib`, persistent indexes with fingerprint recovery, `infinitydb-ann-bench`). The stable core stores normalised vectors in `l2_vectors` and scores them **exactly** — no ANN index. |
| BM25 lexical search | **present** | SQLite FTS5 with real IDF-weighted BM25 scoring in `_recall_atoms` (`k1=1.2`, `b=0.3`), plus a stemmed-prefix fallback for inflection mismatches. |
| Graph traversal in the same pipeline | **present** | `l1_entity_edges` (subject/predicate/object, indexed both ways) is traversed inside `recall` for bridge/multi-hop assembly; this is what Phase 2i–2k bought (multi-hop 0.4939 → 0.6260). |
| Single hybrid query pipeline | **present** | Lexical candidates, optional dense ranking, category routing, temporal filters and chunk assembly are one `recall` call returning ranked, deduplicated memories. |
| Token-budgeted context compiler | **present** | `recall(..., budget_tokens=N)` packs highest-ranked memories into the budget, and `max_tokens`-style callers get an explicit word count back. Measured: 0.8496 @1,170 words, 0.8642 @1,392, 0.8729 @1,426 (`frontier_2l.json`). |
| Deterministic budget policy | **present, measured negative** | `recall(budget_policy=True)` classifies the question by phrase table (factual 250 / preference 400 / temporal 500 / multi_session 800 / procedural 800, `infinitydb/core/budget.py`). On 210 paired LongMemEval-S questions it spends 347.2 tokens for 85.71% session-any, against 557.9 / 89.52% for the constant 600 — and it lands exactly on the constant-400 arm, so the classifier adds nothing over spending the same mean budget. Off by default; a constant 800 dominates both on that harness ([results](longmemeval-s-budget-policy.json)). |
| Warm working set | **present, measured** | Corpus size, mean length and per-term document frequency are cached per scope until the next write (`_window_stats_cache`, `_window_df_cache`). 200 repeated queries on a 400-turn store, caches cleared per query in the cold arm: p50 **5.56 → 4.84 ms** (1.15×) with identical results. The p95 moved 6.34 → 6.71 ms, i.e. inside host noise — this is a median win, not a tail win. Invisible to LongMemEval by construction (one query per store) ([results](warm-cache-results.json)). |
| 3-zone prompt-cache layout | **present (formatter only)** | `recall(layout="zones")` and `infinitydb/core/layout.py` emit static → semantic → volatile ordered by `(category, event time, id)` rather than score, with a `prefix_hash` over the two stable zones. Tested for byte stability when volatile turns are appended. Actual provider cache-hit rate is **unverified** — that needs a paid API call. |
| MCP server | **present** | `infinitydb/mcp_server.py`, 18 tools (`recall_memory`, `add_memory`, `correct_fact`, `forget`, `audit_export`, `verify_proof`, `infinitydb_add_procedure`, `infinitydb_reinforce`, `infinitydb_link_atoms`, `infinitydb_as_of`, `infinitydb_consolidate`, …). Two transports: `--transport stdio` (spawned by the host) and `--transport sse` (HTTP+SSE on `http.server`, endpoint event then `POST /messages`), both dispatching through one `handle_request` so they cannot drift. Protocol tests in `tests/test_mcp_protocol.py`, transport test in `tests/test_mcp_sprint4.py`. |
| One-command installer and self-check | **present** | `infinitydb install --target [all\|cursor\|claude-code\|claude-desktop]` patches the host configs with the *absolute* interpreter path and writes a timestamped `.bak` of every file it touches, preserving unrelated keys; `infinitydb serve`, `infinitydb status --db …` (active/superseded/archived atoms, typed edges, procedures, proof-chain health) and `infinitydb doctor` (`add` → `supersede_fact` → `consolidate` → `recall` → `verify_proof`, exit 0 only if all pass) are in `infinitydb/cli.py`. Measured on a clean venv: `pip install -e .` 4 s, `infinitydb doctor` 5/5, first `recall()` 53 ms. |
| Encryption at rest (opt-in) | **present behind `[crypto]`** | `InfinityDB` never imports it, so the default install stays at `dependencies = []`. `SovereignVault` (`infinitydb/crypto/sovereign.py`) stores sealed atoms as AES-256-GCM ciphertext (`enc:v1:<nonce>:<ct>`) in a file that is *not* the keyring, with one DEK per `(tenant, user)` in a `0600` keyring file, and hashes the ciphertext so `verify_proof()` still answers after erasure. `shred_entity()` deletes the DEK (O(1)) and later reads return `[shredded]` instead of raising. The trade is stated: the sealed store cannot use the BM25 ranker, so it ranks decrypted payloads itself and its retrieval quality is **unmeasured** — compliance mode, not a faster path. |
| Agent provenance signatures | **present behind `[crypto]`** | `AgentProvenanceSigner` keeps Ed25519 keys per agent in the keyring and signs the canonical tuple `(tenant_id, user_id, subject, predicate, object, valid_from)`; `SovereignVault(require_signed_writes=True)` refuses a write without a signature that verifies, and rejects a valid signature replayed onto different content. |
| Swarm ACLs | **present (role/category)** | `SwarmACL` maps roles to readable/writable memory categories (default roles: admin, writer, reader, guest; unknown role denied). The engine takes it as a duck-typed argument — `add(..., acl=…, agent_roles=[…])` refuses facts it may not write, `recall(..., acl=…, agent_roles=[…])` filters before budget packing — so `infinitydb` itself imports nothing from the extra. Category-level, not per-row ownership: there is still no per-object ACL and no encryption-by-default. |
| REST/gRPC endpoints | **partial** | `server.py` is a FastAPI REST service. gRPC is absent. |
| Reproducible benchmarks incl. P99 latency | **present** | `benchmarks/latency_targets.py` (this work), `benchmarks/reproducible.py`, `benchmarks/arena/` with `verify` re-deriving every metric from raw rows. |
| LoCoMo accuracy | **present** | 1,986 questions: evidence recall 0.8480, in-context 0.5935, 1,426 words median, p50 13.11 ms. |
| LongMemEval accuracy | **partial** | Recall@5 **0.9333** on 180 of 500 questions, 534 words median context, 15.16 ms median latency (`results/longmemeval/infinitydb-k5.jsonl`). The other 320 questions have not been run. |

## The two latency targets, stated as measured

Measured on a 2,000-fact synthetic corpus, 10 tenants, one process, this VM
(`benchmarks/latency_targets.py`, results in
`benchmarks/benchmark_latency_targets.json`):

| Target from the brief | Result | Verdict |
|---|---|---|
| P99 write < 5 ms | 3.53 / 3.76 / 3.77 ms (three runs) | **met** |
| P50 multi-hop read < 10 ms | 5.46 / 5.50 / 5.54 ms | **met** |
| P95 multi-hop read < 10 ms | 6.14 / 6.29 / 7.40 ms | **met** |
| P99 multi-hop read < 10 ms | 8.20 / 10.76 / 12.77 ms (three runs, same code) | **not met, and not stable** |

The p99 read tail is dominated by host scheduling noise on a shared VM: repeat passes
of the identical query set share **zero** of their slowest 1%, and the slow calls
scatter across queries rather than clustering in a code path. It would be dishonest to
quote the 8.20 ms run and call the target met. Two real costs were removed on the way
(see CHANGELOG: memoised `_stem`, one round trip for BM25 corpus stats), which moved
median read latency from 6.05 ms to about 5.5 ms; the remaining tail is not something
caching fixes.

On the LoCoMo conversation corpus (hundreds of turns per question) the same read path
runs at p50 13.11 ms / p95 18.25 ms, because assembly traverses far more text. **The
10 ms target is a small-corpus property, not a general one.**

## Consolidation, as measured

`benchmarks/consolidation_curve.py` ingests each LongMemEval-S haystack once, then
queries the same store at cycle 0 (no consolidation) and after each requested number
of cycles. A cycle is one `consolidate()` pass with a higher retention floor, so dedupe
and promotion reach their fixpoint on cycle 1 and later cycles only archive more. All
470 answerable questions, `k=10`, `budget_tokens=600`, tiktoken `cl100k_base`, dataset
sha256 `d6f21ea9…` ([results](longmemeval-s-consolidation.json)). Cycle 0 reproduces
the published lexical artifact exactly — 91.91 / 70.85 / 48.30 / 77.5 at 563.5
tokens — which is the check that this is the same ranker, not a fork.

| cycle (tau) | tokens/q | p50 search | session-any@10 | session-all@10 | turn-any@10 | KU ordering | merged/q | promoted/q | archived/q |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 (none) | 563.5 | 24.2 ms | 91.91% | 70.85% | 48.30% | 77.46% | 0 | 0 | 0 |
| 1 (0.02) | 561.8 | 17.4 ms | **92.34%** | **71.91%** | **48.94%** | 77.46% | 36.2 | 3.1 | 1.2 |
| 2 (0.05) | 561.9 | 17.2 ms | 92.13% | 71.06% | 48.51% | 80.00% | 36.2 | 3.1 | 4.9 |
| 3 (0.10) | 560.6 | 17.5 ms | 91.91% | 69.79% | 48.09% | 84.29% | 36.2 | 3.1 | 10.7 |
| 5 (0.25) | 557.9 | 17.1 ms | 91.49% | 66.38% | 48.09% | **88.57%** | 36.2 | 3.1 | 34.3 |

The raw-context arm — concatenating the whole haystack, no ranker — costs
**104,040 tokens/question** against 563.5, a 99.46% reduction. Consolidation does
not change that: the budget already caps the context, so its token effect is
−1.0% (563.5 → 557.9).

What the curve says, in the order a reader should distrust it:

- **The default is Pareto-better, not a trade.** At `tau=0.05` (cycle 2) all four
  retrieval metrics are at or above the no-consolidation baseline, knowledge-update
  ordering gains 2.5 points, and search p50 falls 24.2 → 17.2 ms because ~36 duplicate
  atoms have left the FTS candidate scan.
- **`session_all` degrades first.** It peaks at cycle 1 (71.91%) and falls below
  baseline at cycle 3 (69.79%) and cycle 5 (66.38%): folding duplicates loses one of
  two sessions that state the same thing, which is exactly the multi-session
  completeness metric. `session_any` only degrades at cycle 5 (91.91% → 91.49%,
  −0.42 points, `tau=0.25`), which is the cycle the report names.
- **Knowledge-update ordering improves monotonically**, 77.46% → 88.57%, because the
  surviving canonical atom keeps the earlier timestamp and the archive removes the
  stale single mentions competing with it. This is the one metric where aggressive
  archival helps.
- **Caveats.** Cycle-0 search p50 here is 24.2 ms against 13.3 ms in the published
  lexical artifact — a busier host, so only within-run deltas are comparable. No
  reader, no judge, one dataset, one host, and the tau schedule is a choice rather
  than a derived optimum. The token column moves ~1% because packing already bounds
  it; anyone quoting consolidation as a token-cost feature is quoting the raw arm.

## Sprint 3, as measured, and what it does not measure

The four Sprint 3 capabilities are additive and off by default (`recorded_before=None`,
`expand_relations=False`, `epistemic='asserted'`), so the published retrieval numbers
have to be unmoved. Re-running the two rows the report names, on all 470 answerable
questions with the same harness, dataset and budget
(`benchmarks/consolidation_curve.py --cycles 0 2`, [results](sprint3-regression.json),
run fingerprint `25524baff9128ba6`, dataset sha256 `d6f21ea9…`):

| cycle (tau) | tokens/q | session-any@10 | session-all@10 | turn-any@10 | KU ordering |
| --- | --- | --- | --- | --- | --- |
| 0 (none) | 563.5 | **91.91%** | 70.85% | 48.30% | 77.46% |
| 2 (0.05) | 561.9 | 92.13% | 71.06% | 48.51% | **80.00%** |

Every token and quality column is identical to
`longmemeval-s-consolidation.json`, not merely close: 563.5/561.9 tokens, 91.91/92.13
session-any, 70.85/71.06 session-all, 48.30/48.51 turn-any, 77.46/80.00 KU ordering.
Only search p50 moved (24.17 → 24.01 ms, 17.17 → 17.53 ms), which is host noise on a
shared VM and is not a regression in either direction.

The tests that cover the new behaviour are `tests/test_sprint3.py` (11 cases: dual-clock
reads, the interval guards, typed edges and the opt-in hop, procedure round-trip into
Zone 1, promotion/demotion with the proof unchanged, faster decay for `inferred`, and a
legacy database migrating in place); the suite is 268 passing. Writing them found a real
bug the feature would have shipped: every `NOT EXISTS (… old_atom_id …)` filter that
excludes superseded atoms counted *any* relation, so the first `caused_by` edge silently
hid the atom on its source side. All of those filters are now scoped to
`relation='supersedes'` in both dialects.

What this does **not** measure: there is no benchmark for procedures, typed edges or
epistemic state. LongMemEval-S has no skill labels and no task-outcome labels, so
`expand_relations` and `reinforce()` are covered by tests, not by a score. Their value
here is that they exist without moving the numbers that were already published — not
that they were shown to improve retrieval.

## Sprint 4, as measured, and what it does not measure

Sprint 4 added four things and changed no dependency: `[project.dependencies]` is still
`[]`, `cryptography` is an extra, and the write and read paths still make no model or
network call. The measured parts:

| Check | Result |
| --- | --- |
| Clean venv: `pip install -e .` | 4 s, no runtime dependency pulled |
| `infinitydb doctor` on that venv | 5/5 checks pass (`add`, `supersede_fact`, `consolidate`, `recall`, `verify_proof`) |
| First `recall()` in that venv | 53 ms, including import and ingest of two sentences |
| Test suite | 291 passing (23 new across the scheduler, sovereignty, CLI and MCP transport) |

What is measured by test rather than by benchmark, and is therefore a weaker claim:
the scheduler's trigger and idempotency, `shred_entity()` masking with the proof chain
intact, Ed25519 acceptance and rejection, ACL filtering on both write and read, config
patching with backups, and the SSE handshake (`endpoint` event → `POST /messages` →
`message` event). None of those has a retrieval-quality number attached, and the sealed
store has no benchmark at all: it bypasses the ranker that every published number was
measured on, so a buyer should read it as a compliance feature, not a performance one.

## What "100x faster than Mem0/Zep/Cognee" can and cannot be said

The repository measures this engine. It contains adapters that run competitors in
`benchmarks/arena/systems/`, and their numbers are only ever reported as what those
adapters produced on this machine, with the version pinned. No multiplicative speedup
claim is made here, because a fair wall-clock comparison also has to weigh the LLM
calls those systems make in their write path for extraction — a cost this engine does
not pay and cannot simulate.
