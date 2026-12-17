"""LangChain adapters backed by InfinityDB.

Two adapters, both reading and writing the same SQLite file as the engine:

* :class:`InfinityDBChatMessageHistory` — LangChain chat history, plus an
  optional write-through into the engine so the same file answers recall;
* :class:`InfinityDBRetriever` — recall results as ``Document`` objects carrying
  the atom id and its provenance, so a chain can cite what it used.

Neither makes a model call or touches the network. The engine shipped inside
``infinitydb-ai`` has no runtime dependencies, and that stays true here.
"""

from langchain_infinitydb.chat_history import InfinityDBChatMessageHistory
from langchain_infinitydb.retriever import InfinityDBRetriever

__version__ = "0.1.0"

__all__ = ["InfinityDBChatMessageHistory", "InfinityDBRetriever", "__version__"]
