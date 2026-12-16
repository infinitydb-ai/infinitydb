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
only): `RustInfinityDB(path="./agent.db", max_ram_mb=256)`. Networked mode talks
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
- **Memory budget**: `max_ram_mb` sets the SQLite page cache to half the budget;
  the engine keeps no other unbounded in-process cache.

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
python scripts/build_wheel.py              # -> dist/infinitydb_ai-1.6.0-py3-none-linux_x86_64.whl
```

The builder uses only the standard library (`zipfile`, `tomllib`): it runs
`cargo build --release` if needed, copies the package, bundles the native
library, writes `METADATA`/`WHEEL`/`entry_points.txt`/`RECORD`. Because the
binding is a C ABI loaded through `ctypes`, the tag is `py3-none-<platform>`:
no Python headers and no per-Python-version build. Library discovery order is
`INFINITYDB_ENGINE_LIB`, `infinitydb/_native/`, then the repo build output.

Measured on this host: the wheel built (1.4 MB, tag `py3-none-linux_x86_64`),
installed with `pip install --no-deps --target` into a separate directory, and
imported from outside the repository. `engine_library_path()` resolved to the
bundled library, an embedded add/search returned the stored record, and
`InfinityDB(path, backend="rust")` returned `RustBackend`.

Not built: wheels for `linux-aarch64`, `macos-arm64` and `windows-x86_64` (the
tag mapping is in the script and unit-tested; only `linux_x86_64` is built and
installed here), and a `manylinux` tag. PyPI rejects `linux_x86_64`; uploading
needs `auditwheel` or a manylinux build, which no CI job does yet.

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

### Head-to-head: Python engine vs Rust engine **Measured**

`benchmarks/rust_head_to_head.py` (results in
[`benchmarks/rust_head_to_head_results.json`](../benchmarks/rust_head_to_head_results.json)).
One host, 4 vCPU, Linux x86_64, Python 3.12.3, release build; 2026-12-16. The
JSON records base commit `35c6286` (these changes were in the working tree).

Workload: 10 tenants, deterministic dialogue-style records, 32-dimension
hash-embedding vectors, 200 queries per search mode per checkpoint, top-5.
`python` is `InfinityDB.add` + `recall` (legacy dense vectors built by
`index_dense` and timed separately: 0.09 s at 1k, 0.95 s at 10k, 4.17 s at
50k); `rust-embedded` is `RustInfinityDB.add_memory` + `search` through
`ctypes`; `rust-http` is the same client against `infinitydb-engine serve`.

| System | Records | Peak RSS | Ingest | Single write p50 | Lexical p50 / p95 / p99 | Hybrid p50 / p95 / p99 | DB bytes |
| --- | ---: | ---: | ---: | ---: | --- | --- | ---: |
| python | 1,000 | 35.0 MB | 783/s | 1.039 ms | 2.18 / 4.81 / 8.80 ms | 2.48 / 4.38 / 7.09 ms | 6,250,696 |
| python | 10,000 | 51.5 MB | 689/s | 1.081 ms | 19.99 / 33.84 / 46.31 ms | 19.59 / 32.23 / 39.04 ms | 23,049,160 |
| python | 50,000 | 123.5 MB | 627/s | 1.160 ms | 83.41 / 124.54 / 183.25 ms | 79.83 / 133.85 / 150.67 ms | 101,808,872 |
| rust-embedded | 1,000 | 35.2 MB | 1920/s | 0.246 ms | 0.42 / 0.66 / 1.22 ms | 0.79 / 1.11 / 2.84 ms | 5,103,864 |
| rust-embedded | 10,000 | 53.2 MB | 1395/s | 0.293 ms | 3.35 / 6.38 / 9.03 ms | 7.05 / 12.52 / 17.80 ms | 12,218,640 |
| rust-embedded | 50,000 | 145.4 MB | 1432/s | 0.302 ms | 15.52 / 25.50 / 29.51 ms | 31.81 / 47.55 / 62.26 ms | 44,470,640 |
| rust-http | 1,000 | 6.8 MB server (+34.7 MB client) | 1239/s | 0.568 ms | 0.77 / 1.07 / 1.90 ms | 1.15 / 1.48 / 1.74 ms | 5,103,864 |
| rust-http | 10,000 | 15.0 MB server (+47.2 MB client) | 1014/s | 0.611 ms | 3.87 / 6.72 / 9.26 ms | 7.63 / 10.79 / 12.77 ms | 12,218,640 |
| rust-http | 50,000 | 51.1 MB server (+103.2 MB client) | 1007/s | 0.604 ms | 16.24 / 25.49 / 30.10 ms | 32.56 / 43.63 / 55.84 ms | 44,470,640 |

How to read it:

- **Ingest** is the whole write loop including the Python-side embedder for
  Rust and the extraction/commit of `InfinityDB.add` for Python. **Single
  write p50** is the timed store call only (no embedding in either).
- **Peak RSS** is `VmHWM` of the engine process. Embedded Rust runs in the
  Python process (same order of memory as Python at 1k; **higher** at 50k:
  145 MB vs 124 MB, because `max_ram_mb=256` gives SQLite a 128 MB page-cache
  cap). The HTTP server process is much smaller (51 MB at 50k) because the
  client process holds the rest.
- **Hybrid** for Python is `recall(..., dense=(embed, model, 1.0))`; for Rust
  it is one `search(query, vector=...)` call with the same embedder.
- **Search time grows with the tenant slice** for both (5,000 records per
  tenant at the 50k checkpoint): Rust scans the pre-filtered rows exactly, with
  no approximate index.
- The correctness checks in the run passed: a query for a different tenant
  returned no records, and every search returned results.

Limits: two implementations of one project on one synthetic workload, one
host. It is not a comparison with another product and not the LoCoMo dataset.
The published LoCoMo rows are unchanged.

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
- **Wheels for other platforms and PyPI upload.** The builder exists and is
  tested on `linux_x86_64`; `linux-aarch64`, `macos-arm64`, `windows-x86_64`
  and a manylinux tag are not built or published.
- **Remote LangGraph store, remote `import_legacy`, remote `delete_tenant`.**
  Those are embedded-file features only.
- **Full L0-L6 parity in `backend="rust"`.** The facade covers the flat memory
  and key-value calls only; the graph features raise clearly.

## Build and run

```bash
cd rust/infinity-engine
cargo test --release          # 11 unit + 15 integration tests
cargo build --release         # target/release/{libinfinity_engine.so,infinitydb-engine}

./target/release/infinitydb-engine serve --path /tmp/mem.sqlite --port 8080
```

```python
from infinitydb.rust_engine import RustInfinityDB

with RustInfinityDB("/tmp/mem.sqlite", max_ram_mb=128) as db:
    db.add_memory("The refund policy is thirty days", tenant="acme", vector=[0.1, 0.2, 0.3])
    print(db.search("refund policy", tenant="acme")["results"][0]["content"])
    db.set_state("cursor", {"page": 2}, tenant="acme", session="s1")
```

Head-to-head benchmark (from the repository root, after building the crate):

```bash
python benchmarks/rust_head_to_head.py --sizes 1000,10000,50000 --queries 200 \
    --output benchmarks/rust_head_to_head_results.json
```

Python tests: `tests/test_rust_engine.py` and the Rust-only cases in
`tests/test_langgraph_store.py` (skipped automatically when the shared library
is not built; `scripts/verify.sh` builds it before pytest when cargo is
present). `INFINITYDB_ENGINE_LIB=/path/to/libinfinity_engine.so` overrides the
library path.
