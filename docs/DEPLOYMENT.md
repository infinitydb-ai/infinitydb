# Deployment

How to run InfinityDB outside a single developer machine: durability, shared
storage, encryption, resource handling and containers.

## Durability

For file-backed databases, both SDKs use WAL journaling with
`synchronous=FULL`. In WAL mode, SQLite synchronizes the write-ahead log at
commit, providing stronger commit durability at a potential write-throughput
cost. Actual durability still depends on the filesystem, storage device,
operating system, and their honoring of synchronization requests. In-memory
databases do not configure file-backed WAL settings.

## Storage backends

The default install is SQLite and stays dependency-free. Deployments that need a
shared database can use the same storage contract on PostgreSQL 14+ with the
`vector` extension:

```bash
pip install "infinitydb-ai[postgres]"
```

```python
from infinitydb.storage import open_backend

store = open_backend(dsn="postgresql://user@host/infinitydb")
store.append_turns([...])
store.insert_atoms([...])
```

Both backends implement `StorageBackend` from
[`infinitydb/storage/base.py`](../infinitydb/storage/base.py): L0 turns, L1
atoms with the L6 SHA-256 chain assigned inside the write transaction, L2 edge
traversal, FTS5 / tsvector lexical search, pgvector HNSW dense search, L3 persona
state, L4 policies, L5 reinforcement and per-user erasure. Every operation is
scoped to one `(tenant_id, user_id)`; on PostgreSQL each transaction binds the
tenant with `SET LOCAL` and Row-Level Security is enabled and forced.

`InfinityDB(db_path=...)` is the dependency-free default and the path every
published number was measured on. `InfinityDB(dsn=..., tenant_id=...)` runs the
same extraction, turn-window scoring, chunk assembly, budget packing, persona
resolution and provenance code on PostgreSQL:

```python
from infinitydb import InfinityDB

db = InfinityDB(dsn="postgresql://user@host/infinitydb", tenant_id="acme")
db.add("Caroline: I work at the hospital.", user_id="caroline", ts=1_700_000_000)
db.recall("where does Caroline work", n=10, user_id="caroline")
```

Measured on LoCoMo (4 conversations, 99 sessions, 584 questions, `k=10`,
[backend-parity-results.json](../benchmarks/arena/backend-parity-results.json)):
evidence recall@10 **87.97% SQLite vs 88.14% PostgreSQL**; per-question agreement
573/582; at `budget_tokens=420` both score **69.07%**, with 9 gains and 9 losses.
Returned payloads are not byte-identical (84/584) because FTS5 and tsvector order
borderline candidates differently. Search p50/p95 is 64/103 ms on PostgreSQL
against 16/23 ms on SQLite (local socket, pgserver 16.2, one connection): this is
a deployment choice, not a latency win.

SQLite is single-tenant per file. On PostgreSQL each tenant gets its own schema
selected by the connection's `search_path`, so the engine's table names stay
tenant-local even for a superuser that bypasses Row-Level Security. More:
[STORAGE.md](STORAGE.md).

## Sovereignty, signatures and swarm ACLs

Deployments that must prove custody of memory add one extra:

```bash
pip install "infinitydb-ai[crypto]"
```

```python
from infinitydb.crypto import SovereignVault

vault = SovereignVault("memories.sealed.db", keyring_path="keys.keyring")
vault.add("Caroline: I work at the hospital.", user_id="caroline", ts=1_700_000_000)
vault.shred_entity("caroline")      # one DELETE of the data key
# later reads: fact '[shredded]', masked 1, and verify_proof() still passes
```

Atoms are stored as AES-256-GCM ciphertext in a file separate from the keyring
(`enc:v1:<nonce>:<ct>`), so a stolen memory file decrypts nothing and a stolen
keyring holds no data. `verify_proof()` keeps answering after a shred because the
SHA-256 chain is over the ciphertext.

This is a **compliance mode, not a faster path**: sealed atoms cannot use the
BM25 ranker, so the vault ranks decrypted payloads itself and its retrieval
quality is unmeasured. The same extra adds `AgentProvenanceSigner` (Ed25519 over
each write, verified when `require_signed_writes=True`) and `SwarmACL`
(role-based read/write filtering, passed to `add()`/`recall()` as a duck-typed
argument; unknown roles are denied). `import infinitydb` never requires
`cryptography`.

## Resource lifecycle

```python
from infinitydb import AgentMemory

with AgentMemory("agent_memory.db") as memory:
    memory.add("I prefer explicit cleanup.", user_id="agent-1")
    facts = memory.search("cleanup", user_id="agent-1")
```

For long-lived objects managed manually, call `memory.close()` (or `db.close()`
on `InfinityDB`). This closes the SQLite connection; it does not delete the
database file.

## Containers and hosting

```bash
docker-compose up -d     # local containerized deployment
fly launch               # Fly.io
```

REST endpoints are listed in [INTEGRATIONS.md](INTEGRATIONS.md#rest).

The image is defined in [`Dockerfile`](../Dockerfile) and
[`docker-compose.yml`](../docker-compose.yml); `fly.toml` is the Fly.io
template. There is no hosted offering — the waitlist is interest, not a product.

## Verifying a deployment

```bash
infinitydb doctor --db /path/to/memory.db
infinitydb status --db /path/to/memory.db    # active/superseded/archived, edges, L6 verification
infinitydb-evidence                          # PASS/FAIL across install, latency, audit, migration, MCP
```

`doctor` exits non-zero when a check fails, which makes it usable as a container
health check.
