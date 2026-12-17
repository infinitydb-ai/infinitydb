# langchain-infinitydb

LangChain chat history and a retriever, both backed by [InfinityDB](https://github.com/infinitydb-ai/infinitydb):
one SQLite file, no runtime dependencies, and no model call on the read or the
write path.

```bash
pip install langchain-infinitydb
```

The engine itself is `infinitydb-ai`; this package adds the two LangChain
interfaces on top of it and nothing else.

## Chat history

`InfinityDBChatMessageHistory` implements `BaseChatMessageHistory`, so it drops
into `RunnableWithMessageHistory`. The conversation is stored exactly — every
message, its type and its order — so a replay is faithful.

```python
from langchain_core.messages import AIMessage, HumanMessage
from langchain_infinitydb import InfinityDBChatMessageHistory

history = InfinityDBChatMessageHistory(
    "agent_memory.db", user_id="alice", session_id="support-42"
)
history.add_messages([HumanMessage("I use Terraform on AWS.")])
history.add_messages([AIMessage("Noted.")])
print([message.type for message in history.messages])   # ['human', 'ai']
```

With `index_messages=True` (the default) each message is *also* written through
`InfinityDB.add()`, so the file that replays the session also answers recall for
that user. The table stays authoritative; recall is a derived view of it. Pass
`index_messages=False` to keep the conversation out of long-term memory.

`clear()` deletes that session's messages and leaves the engine's extracted facts
alone — clearing a conversation is not the same as forgetting the user. For a
full erasure call `db.delete_user(user_id)`.

## Retriever

`InfinityDBRetriever` turns ranked recall into `Document` objects. `page_content`
is the fact; `metadata` carries the atom id, score, confidence, retention and
timestamp. With `include_proof=True` it also attaches the provenance record and
verifies it against the raw log.

```python
from infinitydb import InfinityDB
from langchain_infinitydb import InfinityDBRetriever

db = InfinityDB("agent_memory.db")
retriever = InfinityDBRetriever(db=db, user_id="alice", k=6, include_proof=True)

docs = retriever.invoke("which cloud tools does the team use")
for document in docs:
    print(document.metadata["atom_id"], document.metadata["proof"]["verified"], document.page_content)
```

Because every hit carries the atom id, a chain can cite the fact it used instead
of asserting it. That is the part a vector store cannot give you: the citation
resolves to a hash over the raw turn.

`respect_abstention=True` returns no documents when the engine flags
`abstain_recommended`. It is off by default, because a retriever that silently
returns nothing is a surprise in a chain; turn it on where a guessed answer is
worse than no answer.

## What this does not do

- **No model call.** Nothing here calls an LLM or an embedding API. Ranking is
  lexical over the file, so the same query on the same file returns the same
  documents.
- **Not a `VectorStore`.** If you want dense vectors, InfinityDB takes a local
  ONNX embedder through `infinitydb-ai[onnx]` and accepts a `dense=` argument on
  `recall()`; a `langchain_core.vectorstores.VectorStore` adapter is not in this
  package.
- **Not a `BaseStore`.** Long-term key/value memory for LangGraph agents ships
  inside the engine as `infinitydb.integrations.langgraph.InfinityDBStore`
  (`pip install "infinitydb-ai[langgraph]"`).

## Compatibility

Tested against `langchain-core` 1.8.5 on Python 3.12, with the tests in this
directory. Two things worth knowing before you pin it:

- `BaseChatMessageHistory` is **deprecated** in `langchain-core` since 1.6.4 and
  scheduled for removal in 2.0.0. This package therefore requires
  `langchain-core>=1.6,<2`. When 2.0 lands, chat history moves to whatever
  replaces it and this class will follow; the retriever has no deprecation on it.
- `langchain_core.memory.BaseMemory` no longer exists in LangChain 1.x. The
  `InfinityDBLangChainMemory` class in the main repository's `examples/` is a
  standalone adapter, not a `BaseMemory` subclass, so it cannot be passed to
  LangChain 1.x APIs. Use the two classes here instead.

## Tests

```bash
pip install -e ".[test]"
pytest -q
```
