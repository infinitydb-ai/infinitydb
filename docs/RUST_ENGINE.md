# InfinityEngine — one Rust engine, embedded or networked

Source: [`rust/infinity-engine`](../rust/infinity-engine). Status labels follow
[`POSITIONING.md`](POSITIONING.md): **Shipped** (in this repository and tested),
**Measured** (a number produced by a run recorded here), **Not built**.

## What is shipped

One Rust crate, `infinity-engine`, compiled to two things from the same code:

| Artifact | Use |
| --- | --- |
| `libinfinity_engine.so` (C ABI) | Embedded mode: loaded into the host process |
| `librust`-free binary `infinitydb-engine` | `serve` (HTTP + MCP), `add`, `search`, `stats`, `import` |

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
commit window and no ghost vector.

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
- `PUT /v1/state`, `GET|DELETE /v1/state/{tenant}/{session}/{key}`
- `POST /mcp` JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call` for
  `add_memory`, `search`, `get_state`, `set_state`, `delete_memory`);
  `GET /mcp` returns the SSE `endpoint` event.

When `--api-key` is set, every route requires `Authorization: Bearer <key>` or
`x-api-key`. The embedded client and the server can open the same SQLite file
in one directory: the server reads what the embedded process wrote.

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

One host (this build VM, 8 GB RAM), release build, 2026-12-16. Synthetic corpus:
2,000 records, 20-word texts over a 30-word vocabulary, 128-dimension Gaussian
vectors, 10 tenants. Embedded Python client (includes the ctypes + JSON
boundary):

- add: 2,000 records in 1.91 s = **1,045 writes/s** (0.96 ms/write);
- hybrid search (text + vector, `tenant` filter, 200-record slice): **p50
  2.20 ms, p95 2.40 ms** over 200 queries;
- store after the run: 2,000 records, 2,000 vectors, 29,561 postings, 30 terms.

This is a synthetic single-host observation, not a comparison with any other
system and not the LoCoMo dataset. The published LoCoMo rows are unchanged.

## Not built

- **PyO3 / maturin extension.** This build environment has no Python headers
  (`python3-dev`) and no root to install them. The embedded binding is a C ABI
  plus `ctypes`, which also keeps the Python side standard-library only.
- **The existing `InfinityDB` class is unchanged.** The Rust client is
  `RustInfinityDB`. No `backend="rust"` flag is wired into `infinitydb.core.engine`.
- **N-API for Node.** Not started.
- **Tonic gRPC.** Not built; no `protoc` in the environment. Networked mode is
  HTTP + MCP over JSON-RPC.
- **HNSW graph index.** Vector search is an exact scan over the pre-filtered
  rows, quantised to SQ8. There is no approximate graph index, and latency on
  corpora larger than the 200-row slice above is not measured.
- **Automatic on-open format upgrade.** The importer is explicit.

## Build and run

```bash
cd rust/infinity-engine
cargo test --release          # 11 unit + 14 integration tests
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

Python tests: `tests/test_rust_engine.py` (skipped automatically when the shared
library is not built). `INFINITYDB_ENGINE_LIB=/path/to/libinfinity_engine.so`
overrides the library path.
