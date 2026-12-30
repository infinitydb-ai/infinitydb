# InfinityEngine — one Rust engine, embedded or networked

Source: [`rust/infinity-engine`](../rust/infinity-engine). Status labels follow
[`POSITIONING.md`](POSITIONING.md): **Shipped** (in this repository and tested),
**Measured** (a number produced by a run recorded here), **Not built**.

## What is shipped

One Rust crate, `infinity-engine`, compiled to two things from the same code:

| Artifact | Use |
| --- | --- |
| `libinfinity_engine.so` (C ABI) | Embedded mode: loaded into the host process |
| `infinitydb-engine` binary | `serve` (HTTP + MCP), `add`, `search`, `stats`, `import` |

Python loads the shared library in-process through `ctypes` (standard library
only): `RustInfinityDB(path="./agent.db")` (embedded default `max_ram_mb=64`;
`infinitydb-engine serve` defaults to 256). Networked mode talks
to `infinitydb-engine serve`: `RustInfinityDB(url="http://localhost:8080",
api_key="...")`. The two modes expose the same methods.

### One memory space, one commit **Shipped**

All three subsystems live in one SQLite file in WAL mode and are written by one
transaction:

- `records` — content, tenant, session, kind, timestamps, SQ8 vector blob;
- `postings` + `doc_stats` — the BM25 inverted index and document lengths;
- `kv` — JSON agent state with optional TTL.

A write updates the record, its postings and its doc length in the same
transaction. Delete and TTL pruning remove all three. There is no separate
vector store, search engine or key-value process, so there is no cross-process
commit window and no ghost vector. `expires_at` is indexed on `records` and
`kv`; without those indexes every write and search scanned the whole table for
expired rows (found by the head-to-head benchmark below, fixed before it was
recorded).

### BM25, SQ8 vectors, prefilter, fusion **Shipped**

- **BM25**: deterministic lowercase tokenizer, Robertson–Sparck Jones idf,
  `k1=1.2`, `b=0.75`, scored from `postings` joined with `doc_stats`.
- **Vectors**: L2-normalised, symmetric SQ8 quantisation (one `i8` per
  dimension plus one `f32` scale), scaled dot product as cosine.
- **Pre-filter**: tenant, session and kind are resolved to a roaring bitmap of
  internal record ids before scoring. Both lists are filtered through it.
- **Fusion**: reciprocal rank fusion, `k=60`; a record in both lists sums both
  contributions. Single-list queries stay ranked by RRF.
- **Budget**: `budget_tokens` packs results with `ceil(chars / 4)` per result.
- **Memory budget**: `max_ram_mb` caps the SQLite page cache at about 75% of
  the budget (negative `cache_size` in KiB) and sets `mmap_size=0` so mapped
  file pages do not count as RSS. Embedded clients default to 64 MB;
  `infinitydb-engine serve` defaults to 256 MB. The engine keeps no other
  unbounded in-process cache.

### Networked server **Shipped**

`infinitydb-engine serve --path <db> --port 8080 [--api-key KEY]` serves:

- `GET /healthz`, `GET /v1/stats`, `GET /v1/namespaces`
- `POST /v1/memories`, `DELETE /v1/memories/{id}`
- `GET /v1/search?q=&tenant=&session=&limit=&budget_tokens=`, `POST /v1/search`
- `PUT /v1/state`, `GET /v1/state?tenant=&session_prefix=&key_prefix=` (list),
  `GET|DELETE /v1/state/{tenant}/{session}/{key}`
- `POST /mcp` JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call` for
  `add_memory`, `search`, `get_state`, `set_state`, `delete_memory`);
  `GET /mcp` returns the SSE `endpoint` event.

When `--api-key` is set, every route requires `Authorization: Bearer <key>` or
`x-api-key`. The embedded client and the server can open the same SQLite file
in one directory: the server reads what the embedded process wrote.

### Existing surface: `InfinityDB(..., backend="rust")` **Shipped**

`InfinityDB(path, backend="rust")` returns a
[`RustBackend`](../infinitydb/core/rust_backend.py) when the shared library is
built. No import changes:

```python
from infinitydb import InfinityDB

db = InfinityDB("agent_memory.db", backend="rust")
db.add("I prefer refund policy checks in Python", user_id="alice", session_id="s1")
print(db.recall("refund policy", user_id="alice", n=5)["results"])
```

Implemented on the flat Rust store: `add` (with `ts` stored as `created_at`),
`recall` (BM25 with `session_id` and `budget_tokens`; results carry `id`, `fact`,
`score`, `ts`, `kind`), `delete_user`, legacy `put`/`get`/`delete`/`len`, `stats`,
`close` and the context manager.

Refused, not silently changed: the L0-L6 graph features (`get_persona`,
`get_proof`, `add_policy`, `retain`, `supersede_fact`, consolidation, the
retention journal), `extractor`/`acl`/`agent_roles`, `normalise_dates`,
`recorded_at`, and `recall` options such as `as_of`, `dense`, `rerank` and
`entities`. They raise `NotImplementedError` with the option name. `importance`,
`auto_supersede` and `reinforce` are accepted for call compatibility and have
no effect (the flat store has no importance weight and no fact graph).

When the shared library is not built, `backend="rust"` emits a
`RuntimeWarning` and opens the legacy Python engine instead (legacy file
format). Check `db.backend` (`"rust"` or `"python"`). The default
`backend="python"` path is unchanged, and so is every published benchmark row.

### LangGraph store: `InfinityDBStore(..., backend="rust")` **Shipped**

`InfinityDBStore(db_path=..., backend="rust")` returns a
[`RustInfinityDBStore`](../infinitydb/integrations/langgraph.py), a LangGraph
`BaseStore` on the embedded Rust engine:

- `batch` / `abatch`, `get`, `put`, `search`, `list_namespaces`;
- TTL and `refresh_ttl` (TTLs shorter than a second work: expiry is kept in the
  item envelope, not as whole-second SQL TTL);
- metadata filters (`$eq`, `$ne`, `$gt`, `$gte`, `$lt`, `$lte`, `$in`, `$nin`)
  and namespace prefix/suffix conditions, same as the Python store;
- the catalog lives in the engine's `kv` table under tenant `lg_store`, one
  session per namespace (`"/" + "/".join(namespace)`); each indexed item has one
  engine record in a tenant derived from its namespace (same digest as the
  Python store), so search is the Rust BM25 ranker and namespaces stay isolated.

Options the Python store has but this backend does not (`dsn`, `tenant_id`,
`budget_tokens`, `rerank`, `rerank_top_k`, `dense`, `reinforce_on_search`)
raise `NotImplementedError`. With the library missing it warns and falls back
to the Python store. Embedded file mode only; there is no `url=`/remote store.

### MCP server **Shipped**

- `INFINITYDB_BACKEND=rust infinitydb-mcp` serves the flat tools
  (`add_memory`, `recall_memory`, `forget`) from the Rust engine. Tools that
  need the L0-L6 graph return a JSON-RPC error that names the missing method.
  With the library missing it warns and falls back to the Python engine.
- Zero-config alternative: `infinitydb-engine serve --path <db> --port 8080`
  exposes MCP at `/mcp` with `add_memory`, `search`, `delete_memory`,
  `get_state`, `set_state`.

### Wheel packaging: one binary per platform, `py3-none-<platform>` **Shipped (Linux x86_64 tested)**

`python scripts/build_wheel.py` builds a platform wheel with the compiled
library bundled at `infinitydb/_native/<lib>`:

```bash
python scripts/build_wheel.py              # -> dist/infinitydb_ai-1.7.0-py3-none-linux_x86_64.whl
```

The builder uses only the standard library (`zipfile`, `tomllib`): it runs
`cargo build --release` if needed, copies the package, bundles the native
library, writes `METADATA`/`WHEEL`/`entry_points.txt`/`RECORD`. Because the
binding is a C ABI loaded through `ctypes`, the tag is `py3-none-<platform>`:
no Python headers and no per-Python-version build. Library discovery order is
`INFINITYDB_ENGINE_LIB`, `infinitydb/_native/`, then the repo build output.

CI passes `--platform-tag` and `--lib-path` to override the tag and choose the
built library:

```bash
python scripts/build_wheel.py \
    --lib-path rust/infinity-engine/target/release/libinfinity_engine.so \
    --platform-tag manylinux_2_28_x86_64
```

Measured on this host: the wheel built (1.4 MB, tag `py3-none-linux_x86_64`),
installed with `pip install --no-deps --target` into a separate directory, and
imported from outside the repository. `engine_library_path()` resolved to the
bundled library, an embedded add/search returned the stored record, and
`InfinityDB(path, backend="rust")` returned `RustBackend`. A wheel built with
`--platform-tag manylinux_2_28_x86_64` installed and ran the same way on this
host; it was **not** built inside a manylinux container, so its glibc symbol
baseline is not auditwheel-verified here.

Not built on this host: wheels for `linux-aarch64`, `macos-arm64` and
`windows-x86_64`, and the manylinux container build. The tag mapping and the
`--platform-tag` / `--lib-path` path are unit-tested.

`.github/workflows/release-wheels.yml` builds all four (manylinux_2_28 x86_64
and aarch64 in the official `quay.io/pypa/manylinux_2_28_*` containers with
`auditwheel show`, macOS arm64, Windows x86_64, each with an install smoke
test). **Measured in CI**: run 49897552054 on 2026-12-16 (commit `8c1f9a3`,
branch `feat/reproducible-benchmark-runner`, triggered by a temporary branch
push rule that was removed again in `9b974ec`) passed all four jobs.
`auditwheel show` saw glibc symbol versions up to `GLIBC_2.28` on both
architectures (x86_64: up to 2.28; aarch64: 2.17, 2.18, 2.25, 2.28). Each
smoke test installed the wheel in a clean venv, imported `infinitydb` from
`site-packages`, resolved the bundled library at
`site-packages/infinitydb/_native/<lib>`, and ran an embedded add and search.
The four wheels were uploaded as workflow artifacts (about 1.4 MB each). The
first push run failed and found three workflow bugs that were fixed in
`ead72f0` and `8c1f9a3`: `auditwheel show` needs a wheel path, not a `.so`;
`x86_64-pc-windows-msvc` was not installed by rustup on Windows; and the
smoke script ran from the repo root, so the checkout shadowed the installed
wheel until it was run with `python -I`.

### Legacy importer **Shipped**

`infinitydb-engine import --path <unified.db> --legacy <old.sqlite> [--archive]`
(or `RustInfinityDB.import_legacy(path, archive=True)`) reads an existing
InfinityDB Python SQLite store:

| Source table | Becomes |
| --- | --- |
| `l1_atoms` | `memory` record per atom, tenant = `user_id`, `created_at` = `ts` |
| `l1_turn_windows` | `turn` record per window, with its `l2_vectors` row quantised to SQ8 |
| `legacy_memories` | state entries under tenant `default`, session `legacy` |

Re-running skips external ids that already exist. The importer verifies that
`imported + skipped == total` for each table and renames the legacy file to
`*.imported.bak` only when that check holds and the file actually had source
rows. It is an explicit command, not an automatic upgrade on open.

## Measured

### Head-to-head: InfinityDB engines and an external SQLite FTS5 + sqlite-vec baseline **Measured**

`benchmarks/rust_head_to_head.py` (results in
[`benchmarks/rust_head_to_head_results.json`](../benchmarks/rust_head_to_head_results.json)).
One host, 4 vCPU, Linux x86_64, Python 3.12.3, SQLite 3.45.1, sqlite-vec
v0.1.9, release build; 2026-12-16 (20:11 UTC). The JSON records base commit
`b826721` (the external-baseline change to the harness was uncommitted in the
working tree). Embedded Rust runs with `max_ram_mb=64`; the HTTP server uses
its default 256. The synthetic embedder's token cache is bounded to 4,096
entries (see the negative result below).

Workload: 10 tenants, deterministic dialogue-style records, 32-dimension
hash-embedding vectors, 200 queries per search mode per checkpoint, top-5.
`python` is `InfinityDB.add` + `recall` (legacy dense vectors built by
`index_dense` and timed separately: 0.15 s at 1k, 1.37 s at 10k, 4.42 s at
50k); `rust-embedded` is `RustInfinityDB.add_memory` + `search` through
`ctypes`; `rust-http` is the same client against `infinitydb-engine serve`.
`sqlite-vec` is an external baseline, added with `--include-external`: one
Python process and one SQLite file with an FTS5 table for lexical search
(`unicode61` tokenizer, `bm25`, OR of the query tokens, tenant filter) and a
`sqlite-vec` `vec0` table for dense search (`float[32]`, cosine, tenant as a
partition key). Each record is one transaction that inserts into both tables.
Hybrid search runs one FTS5 query and one `vec0` KNN query (top-20 each) and
fuses them with Reciprocal Rank Fusion (k=60). It uses the same synthetic
embedder (query embedding inside the hybrid timer) and needs
`pip install sqlite-vec`. It is a third-party library stack, not a vendor
agent-memory product.

| System | Records | Peak RSS | Ingest | Single write p50 | Lexical p50 / p95 / p99 | Hybrid p50 / p95 / p99 | DB bytes |
| --- | ---: | ---: | ---: | ---: | --- | --- | ---: |
| python | 1,000 | 35.2 MB | 647/s | 1.184 ms | 2.28 / 5.28 / 12.02 ms | 2.58 / 4.56 / 7.39 ms | 6,246,600 |
| python | 10,000 | 42.7 MB | 596/s | 1.216 ms | 21.82 / 41.97 / 56.29 ms | 21.94 / 36.73 / 46.45 ms | 23,697,312 |
| python | 50,000 | 59.6 MB | 612/s | 1.183 ms | 86.02 / 137.76 / 188.50 ms | 80.41 / 131.15 / 160.34 ms | 101,569,960 |
| rust-embedded | 1,000 | 35.4 MB | 1734/s | 0.251 ms | 0.43 / 0.67 / 0.69 ms | 0.79 / 1.01 / 1.07 ms | 5,103,864 |
| rust-embedded | 10,000 | 44.1 MB | 1380/s | 0.284 ms | 3.41 / 6.68 / 8.84 ms | 7.08 / 12.23 / 16.06 ms | 12,218,640 |
| rust-embedded | 50,000 | 81.5 MB | 1305/s | 0.298 ms | 17.34 / 33.08 / 39.26 ms | 36.01 / 52.95 / 65.20 ms | 44,470,640 |
| rust-http | 1,000 | 7.0 MB server (+35.5 MB client) | 1087/s | 0.582 ms | 0.79 / 1.78 / 3.16 ms | 1.17 / 1.99 / 4.00 ms | 5,103,864 |
| rust-http | 10,000 | 15.1 MB server (+38.6 MB client) | 883/s | 0.647 ms | 4.05 / 6.76 / 9.79 ms | 7.68 / 12.51 / 17.31 ms | 12,218,640 |
| rust-http | 50,000 | 51.2 MB server (+39.5 MB client) | 848/s | 0.648 ms | 17.86 / 31.02 / 38.99 ms | 36.19 / 56.06 / 64.35 ms | 44,470,640 |

How to read it:

- **Ingest** is the whole write loop including the Python-side embedder for
  Rust and sqlite-vec, and the extraction/commit of `InfinityDB.add` for
  Python. **Single write p50** is the timed store call only (no embedding in
  any system).
- **Peak RSS** is `VmHWM` of the system's process. Embedded Rust and
  `sqlite-vec` both run inside a Python process, so their RSS includes the
  Python interpreter. The HTTP server process is separate from its client
  process, whose RSS is reported in parentheses.
- **External baseline result — Rust does not lead on p50 latency, RSS or
  ingest at 50k.** `sqlite-vec` had the lower p50 at every size (50k: lexical
  15.40 ms vs 17.21 ms embedded / 17.89 ms HTTP; hybrid 16.11 ms vs 35.06 ms
  embedded / 36.20 ms HTTP), the smaller process (36.5 MB vs 81.7 MB embedded
  / 51.4 MB HTTP server) and file (28.2 MB vs 44.5 MB), and the higher ingest
  rate (2,615/s vs 1,286/s embedded / 880/s HTTP). Rust had the tighter tail
  at 50k (lexical p95 26.09 ms vs 55.05 ms; hybrid p99 49.14 ms vs 71.16 ms).
  This run did not profile why, so no cause is claimed. The comparison is
  also not like-for-like in every detail: the fusion inputs differ (Rust
  fuses inside `search`; the baseline uses RRF over top-20 of each list), and
  `sqlite-vec` is a bare SQLite stack with no state/KV, expiry or audit
  features.
- **Negative result on `max_ram_mb`**: an earlier run of this table used
  `max_ram_mb=256` and reported embedded 145.4 MB vs Python 123.5 MB at 50k.
  Re-running with `max_ram_mb=64` and `mmap_size=0` left embedded RSS at
  145.5 MB: lowering the page-cache cap alone did not reduce measured RSS.
  The cause was in the harness, not the engine: the synthetic embedder cached
  one 32-float vector per unique token, and 50k records contain ~51k unique
  tokens (the record index), adding ~60-100 MB to every Python process
  (visible as the 103 MB HTTP client in the old run). This run bounds that
  cache to 4,096 entries. The two changes were not isolated in separate runs.
  The `PRAGMA cache_size=-49152` and `mmap_size=0` settings are verified by a
  Rust test.
- **Hybrid** for Python is `recall(..., dense=(embed, model, 1.0))`; for Rust
  it is one `search(query, vector=...)` call with the same embedder.
- **Search time grows with the tenant slice** for all systems (5,000 records
  per tenant at the 50k checkpoint). Neither Rust nor the baseline uses an
  approximate graph index in this setup.
- The correctness checks in the run passed: a query for a different tenant
  returned no records in every system, and every checkpoint returned 1,470
  results over 400 searches.

Limits: three implementations of one project plus one external library stack,
one synthetic workload, one host. It is not a comparison with any vendor
memory product and not a LoCoMo / LongMemEval / BEAM accuracy score. Not
measured for any system: LLM fact extraction, graph or multi-hop linking,
answer accuracy, concurrency, crash durability, recall quality.

#### Earlier run (2026-12-16 19:47 UTC, commit `b826721`) **Measured**

Same three InfinityDB systems, same host, before the external baseline was
added to the harness. Re-running the unchanged systems above shifted some
numbers modestly (for example Python ingest 612/s to 503/s, embedded lexical
p50 17.34 ms to 17.21 ms, embedded hybrid p50 36.01 ms to 35.06 ms). Both
sets are kept here rather than replacing one silently.

| System | Records | Peak RSS | Ingest | Single write p50 | Lexical p50 / p95 / p99 | Hybrid p50 / p95 / p99 | DB bytes |
| --- | ---: | ---: | ---: | ---: | --- | --- | ---: |
| python | 1,000 | 35.2 MB | 647/s | 1.184 ms | 2.28 / 5.28 / 12.02 ms | 2.58 / 4.56 / 7.39 ms | 6,246,600 |
| python | 10,000 | 42.7 MB | 596/s | 1.216 ms | 21.82 / 41.97 / 56.29 ms | 21.94 / 36.73 / 46.45 ms | 23,697,312 |
| python | 50,000 | 59.6 MB | 612/s | 1.183 ms | 86.02 / 137.76 / 188.50 ms | 80.41 / 131.15 / 160.34 ms | 101,569,960 |
| rust-embedded | 1,000 | 35.4 MB | 1734/s | 0.251 ms | 0.43 / 0.67 / 0.69 ms | 0.79 / 1.01 / 1.07 ms | 5,103,864 |
| rust-embedded | 10,000 | 44.1 MB | 1380/s | 0.284 ms | 3.41 / 6.68 / 8.84 ms | 7.08 / 12.23 / 16.06 ms | 12,218,640 |
| rust-embedded | 50,000 | 81.5 MB | 1305/s | 0.298 ms | 17.34 / 33.08 / 39.26 ms | 36.01 / 52.95 / 65.20 ms | 44,470,640 |
| rust-http | 1,000 | 7.0 MB server (+35.5 MB client) | 1087/s | 0.582 ms | 0.79 / 1.78 / 3.16 ms | 1.17 / 1.99 / 4.00 ms | 5,103,864 |
| rust-http | 10,000 | 15.1 MB server (+38.6 MB client) | 883/s | 0.647 ms | 4.05 / 6.76 / 9.79 ms | 7.68 / 12.51 / 17.31 ms | 12,218,640 |
| rust-http | 50,000 | 51.2 MB server (+39.5 MB client) | 848/s | 0.648 ms | 17.86 / 31.02 / 38.99 ms | 36.19 / 56.06 / 64.35 ms | 44,470,640 |

### Smaller synthetic check (earlier build) **Measured**

One host (this build VM, 8 GB RAM), release build, 2026-12-16, 2,000 records,
20-word texts over a 30-word vocabulary, 128-dimension Gaussian vectors, 10
tenants, before the expiry indexes were added: add 1,045 writes/s (0.96
ms/write through the Python embedded client); hybrid search on a 200-record
tenant slice p50 2.20 ms, p95 2.40 ms over 200 queries; 29,561 postings, 30
terms. Superseded for larger sizes by the head-to-head table above.

## Not built

- **PyO3 / maturin extension.** Not needed by the shipped binding (C ABI +
  `ctypes`, standard library only), and this build environment has no Python
  headers (`python3-dev`) and no root to install them.
- **N-API for Node.** Not started.
- **Tonic gRPC.** Not built; no `protoc` in the environment. Networked mode is
  HTTP + MCP over JSON-RPC.
- **HNSW graph index.** Vector search is an exact scan over the pre-filtered
  rows, quantised to SQ8. There is no approximate graph index.
- **Automatic on-open format upgrade.** The importer is explicit.
- **PyPI upload.** Done for 1.7.0 (2026-12-17). `publish-pypi.yml` builds and
  smoke-tests manylinux_2_28 x86_64 / aarch64, macOS arm64 and Windows x86_64,
  then uploads them with the sdist and pure-Python wheel through the PyPI
  trusted publisher already registered for that workflow (dispatch run
  49998488715 passed all five jobs; PyPI lists all six files for 1.7.0).
  Wheel publishing uses `publish-pypi.yml`, not `release-wheels.yml`, because
  PyPI has a trusted publisher only for the former. `release-wheels.yml` is
  kept as a manual build-only matrix. Two bugs were fixed on the way: a
  missing `PYPI_API_TOKEN` secret was never set (the working workflow uses
  OIDC), and `scripts/build_wheel.py` wrote `entry_points.txt` without the
  `[console_scripts]` header, which PyPI rejects with HTTP 400.
- **Remote LangGraph store, remote `import_legacy`, remote `delete_tenant`.**
  Those are embedded-file features only.
- **Full L0-L6 parity in `backend="rust"`.** The facade covers the flat memory
  and key-value calls only; the graph features raise clearly.

## Build and run

```bash
cd rust/infinity-engine
cargo test --release          # 12 unit + 16 integration tests
cargo build --release         # target/release/{libinfinity_engine.so,infinitydb-engine}

./target/release/infinitydb-engine serve --path /tmp/mem.sqlite --port 8080
```

```python
from infinitydb.rust_engine import RustInfinityDB

with RustInfinityDB("/tmp/mem.sqlite") as db:  # default max_ram_mb=64
    db.add_memory("The refund policy is thirty days", tenant="acme", vector=[0.1, 0.2, 0.3])
    print(db.search("refund policy", tenant="acme")["results"][0]["content"])
    db.set_state("cursor", {"page": 2}, tenant="acme", session="s1")
```

Head-to-head benchmark (from the repository root, after building the crate):

```bash
python benchmarks/rust_head_to_head.py --sizes 1000,10000,50000 --queries 200 \
    --output benchmarks/rust_head_to_head_results.json

# Also run the external SQLite FTS5 + sqlite-vec baseline (needs pip install sqlite-vec)
python benchmarks/rust_head_to_head.py --include-external --sizes 1000,10000,50000 \
    --queries 200 --output benchmarks/rust_head_to_head_results.json
```

## Event log and replay

The engine keeps an append-only `events` table in the same SQLite file. Each
`add_memory` call appends a `remember` event inside the same transaction as the
record, so a committed memory always has its log row. Each row links to the
previous row by SHA-256, so edits to a row break the chain at that row
(`verify()`). `replay` derives facts from `assert` events in event-time order
and prints a JSON report; `as_of(ts)` verifies the chain first and fails closed
when it is broken. `replay --path <db> --head <hash>` and `verify_head(expected)`
compare the chain head with a hash kept **outside** the database. Store that
head hash elsewhere (a log, a separate signed checkpoint, another system): a
shortened chain is internally valid, and a head kept in the same mutable file
can be rewritten by anyone who can rewrite the events. Together these checks
make the log tamper-evident against local edits; they do not make it
immutable against someone who controls the database and the external anchor.

Checkpoint rotation and recovery: record `{head, seq, date}` each time you
anchor (for example once per backup or per day) in an append-only external list,
not only the latest value, so an old copy can still prove a later chain. Keep at
least one copy outside the backup system that holds the database. To recover,
restore a database copy, call `verify_head` with the checkpoint from that copy's
date, then replay forward from the event log. If the anchor is lost, `verify()`
still detects edits inside the remaining chain, but it cannot detect a shortened
tail; treat the log as unanchored until a new checkpoint is recorded. A restored
older database with a newer expected head fails `verify_head`, which is the
correct result; restore the matching backup or accept the older state as a
new anchor.

Python tests: `tests/test_rust_engine.py` and the Rust-only cases in
`tests/test_langgraph_store.py` (skipped automatically when the shared library
is not built; `scripts/verify.sh` builds it before pytest when cargo is
present). `INFINITYDB_ENGINE_LIB=/path/to/libinfinity_engine.so` overrides the
library path.
