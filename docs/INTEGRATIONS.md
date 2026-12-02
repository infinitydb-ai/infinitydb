# Integrations

What ships in the wheel, what ships in the repository, and how to wire each
framework. Nothing here needs a key or a network call.

| Framework | Where it lives | Install |
| --- | --- | --- |
| MCP hosts (Claude Code, Cursor, Windsurf, Claude Desktop) | `infinitydb.mcp_server` — **in the wheel**, 18 tools | `pip install infinitydb-ai` |
| LangGraph | `infinitydb.integrations.langgraph` — **in the wheel** | `pip install "infinitydb-ai[langgraph]"` |
| LangChain | `integrations/langchain-infinitydb` — **its own PyPI distribution** | `pip install langchain-infinitydb` |
| CrewAI | `examples/crewai_integration.py` — repository | clone the repo |
| LlamaIndex | `examples/llamaindex_integration.py` — repository | clone the repo |
| Vercel AI SDK | `examples/vercel_ai_integration.js` — repository | copy the file |
| REST / HTTP | `server.py` — repository | `docker-compose up -d` |

The adapters marked *repository* are working code that is not yet published as
its own distribution. Until they are, importing them means running from a clone:

```bash
git clone https://github.com/infinitydb-ai/infinitydb.git
cd infinitydb && pip install -e ".[dev]"
```

If you need one of the remaining adapters as its own distribution, open an issue
titled `package request: <framework>` — that is how the priority gets set.

---

## MCP: Claude Code, Cursor, Windsurf, Claude Desktop

InfinityDB is an MCP server first. No clone, no API key, no service to run.

```bash
pip install infinitydb-ai
infinitydb doctor                 # 5/5 end-to-end checks
infinitydb install --target all   # writes config for Cursor, Claude Code, Claude Desktop
```

`install` writes the absolute path of the interpreter that ran it, so the host
starts the same virtualenv the package is installed in, and it copies every
config it touches to a timestamped `.bak` first.

No virtualenv to keep in sync:

```bash
claude mcp add infinitydb -- uvx --from infinitydb-ai infinitydb-mcp
```

Remote or shared server:

```bash
infinitydb serve --transport sse --port 8765
infinitydb install --target cursor --transport sse
```

### The 18 tools

| Tool | What it does |
| --- | --- |
| `recall_memory` | Recall scoped by session, entity, dual-clock point-in-time and token budget |
| `add_memory` | Store a turn, decision or note; facts extracted deterministically |
| `get_persona` | Resolved preference profile for a user |
| `correct_fact` | Mark a fact superseded by a newer one; the old fact stays auditable |
| `forget` | Erase one user's memory, returning per-layer deletion counts |
| `add_policy` | Governance rule or SOP that recall surfaces to the agent |
| `verify_proof` | SHA-256 provenance record for an atomic fact |
| `audit_export` | Tamper-evident audit bundle for one user |
| `audit_verify` | Verify a bundle offline, optionally against a recorded anchor |
| `erase_with_receipt` | Erase and return a signed receipt naming the pre-erasure digest |
| `entity_graph` | Follow typed relation edges (`works_at`, `lives_in`, …) |
| `contradictions` | Audit trail of what was replaced, by what |
| `stats` | Counts per memory layer |
| `infinitydb_add_procedure` | Store a replayable procedure: trigger pattern plus ordered steps |
| `infinitydb_reinforce` | Record whether a memory helped on a real task; promotes or decays it |
| `infinitydb_link_atoms` | Typed edge between two memories (`caused_by`, `part_of`, …) |
| `infinitydb_as_of` | Point-in-time recall on both clocks: valid time and recorded time |
| `infinitydb_consolidate` | Run one deterministic consolidation pass now |

### Capture hook

MCP is pull — the agent has to decide to look. `infinitydb.capture` push-ingests
a transcript incrementally, so it is safe to run from a `Stop` hook after every
turn: a byte-offset state file means only new lines are read and nothing is
stored twice.

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command",
  "command": "python -m infinitydb.capture --transcript \"$CLAUDE_TRANSCRIPT_PATH\""}]}]}}
```

Measured cost of adoption: 0 third-party packages, ~2 ms p50 per recall through
the transport, 19.8 MB peak RSS. Full host configuration: [MCP_SERVER.md](MCP_SERVER.md).

---

## LangGraph

A drop-in `langgraph.store.base.BaseStore`, so any LangGraph agent that takes a
`store=` gets InfinityDB's ranking instead of an in-memory dict.

```bash
pip install "infinitydb-ai[langgraph]"
```

```python
from infinitydb.integrations.langgraph import InfinityDBStore

store = InfinityDBStore(db_path="agent_memory.db")
# or multi-tenant: InfinityDBStore(dsn="postgresql://...", tenant_id="acme")

store.put(("acme", "alice", "preferences"), "diet", {"rule": "vegetarian"})
store.search(("acme", "alice"), query="dietary restrictions", limit=5)
```

`put`/`aput` ingest deterministically (no LLM call: 32.9 ms p50 per session on
SQLite, 2.20 ms p50 per `add()` across the 100k-atom PostgreSQL run), and
`search`/`asearch` call `recall()`, optionally with a token budget or the local
ONNX reranker. Namespaces map to engine `user_id`s, so recall never crosses a
namespace. `GetOp`, `PutOp`, `SearchOp` and `ListNamespacesOp` are implemented
for both `batch()` and `abatch()`, including metadata filters, TTL
expiry/refresh and namespace prefix/suffix/depth queries.

---

## LangChain

Ships as `langchain-infinitydb`, in this repository at
[`integrations/langchain-infinitydb`](../integrations/langchain-infinitydb) and
on PyPI under that name. It provides two `langchain-core` interfaces over the
same file: `InfinityDBChatMessageHistory` (`BaseChatMessageHistory`) and
`InfinityDBRetriever` (`BaseRetriever`).

```bash
pip install langchain-infinitydb
```

```python
from infinitydb import InfinityDB
from langchain_infinitydb import InfinityDBChatMessageHistory, InfinityDBRetriever

db = InfinityDB("agent_memory.db")
history = InfinityDBChatMessageHistory(db, user_id="sarah_c", session_id="support-1")
retriever = InfinityDBRetriever(db=db, user_id="sarah_c", k=6, include_proof=True)
```

With `index_messages=True` (the default) a saved message is also written through
`add()`, so the file that replays the session also answers recall. Each
`Document` the retriever returns carries the atom id and, with
`include_proof=True`, a provenance record verified against the raw log.

**Read this before you pin it.** `langchain_core.memory.BaseMemory` was removed
in LangChain 1.x, so the `InfinityDBLangChainMemory` class in
[`examples/langchain_integration.py`](../examples/langchain_integration.py) is a
standalone adapter rather than a `BaseMemory` subclass — it cannot be passed to
LangChain 1.x APIs, and the example is kept for the engine-side pattern it
demonstrates. Separately, `BaseChatMessageHistory` is deprecated in
`langchain-core` since 1.6.4 and scheduled for removal in 2.0.0, which is why the
package pins `langchain-core>=1.6,<2`. Both facts are stated in the package
[README](../integrations/langchain-infinitydb/README.md) rather than left for a
user to discover. Tested against `langchain-core` 1.8.5.

## CrewAI

Shared memory with role-based partitioning and L4 governance guardrails for
multi-agent teams.

```python
from examples.crewai_integration import InfinityDBCrewMemory
from infinitydb import InfinityDB

db = InfinityDB("agent_memory.db")
memory = InfinityDBCrewMemory(db=db, agent_role="researcher")
```

## LlamaIndex

Drop-in conversational memory for query engines, chat engines and agent pipelines.

```python
from examples.llamaindex_integration import InfinityDBLlamaMemory

memory = InfinityDBLlamaMemory(db_path="agent_memory.db", user_id="robert_m")
context = memory.get(input_text="What are user requirements?")
```

## Vercel AI SDK

Middleware for Node.js and Next.js apps that enriches prompt context with local
memory retrieval.

```javascript
const { InfinityDBVercelMemory } = require("./examples/vercel_ai_integration");

const memory = new InfinityDBVercelMemory({ userId: "alex_dev" });
const enrichedPrompt = await memory.enrichPrompt("Generate component architecture");
```

## REST

`server.py` exposes the engine over HTTP; `docker-compose.yml` runs it.

| Endpoint | Purpose |
| --- | --- |
| `POST /add` | Ingest dialogue turns and extract atomic facts |
| `POST /search` | Hybrid memory recall |
| `POST /recall` | Full L0–L6 recall with causal graph and policies |
| `GET /health` | Liveness check on SQLite WAL |
| `GET /stats` | Memory layer statistics |

See [DEPLOYMENT.md](DEPLOYMENT.md).
