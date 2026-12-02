"""InfinityDB recall as LangChain ``Document`` objects.

The engine returns ranked facts, each with the atom id it came from and a
SHA-256 provenance record behind it. A retriever has to hand LangChain
``Document`` objects, so this adapter puts the atom id, score and provenance
into ``metadata`` and leaves ``page_content`` as the fact itself. That is what
lets a chain cite a claim it used instead of asserting it.

Every recall here is deterministic and model-free: the ranking comes from the
engine's lexical scoring over the file, so the same query on the same file
returns the same documents and no tokens are spent.
"""

from __future__ import annotations

from typing import Any

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from pydantic import ConfigDict

from infinitydb import InfinityDB


class InfinityDBRetriever(BaseRetriever):
    """A retriever that reads InfinityDB's ranked recall.

    Example:
        ```python
        from infinitydb import InfinityDB
        from langchain_infinitydb import InfinityDBRetriever

        db = InfinityDB("agent_memory.db")
        retriever = InfinityDBRetriever(db=db, user_id="alice", k=6)
        docs = retriever.invoke("which cloud tools does the team use")
        print(docs[0].page_content, docs[0].metadata["atom_id"])
        ```

    Args:
        db: an open ``InfinityDB``. The retriever never closes it.
        user_id: the recall scope. Facts written for another user are never
            returned.
        session_id: optional session filter, if history was indexed per session.
        k: how many documents to return at most.
        score_threshold: drop hits scored below this. ``0.0`` keeps everything
            the engine returned.
        include_proof: run ``get_proof()`` per hit and attach the verified
            provenance record under ``metadata["proof"]``. This costs one lookup
            per document; turn it on where citations matter.
        respect_abstention: when the engine flags
            ``abstain_recommended``, return no documents. Off by default, because
            a retriever that silently drops everything is a surprise; on is the
            honest setting when the answer must not be guessed.
    """

    # ``db`` is the engine, not a pydantic model, so arbitrary types must be
    # allowed for the field to validate.
    model_config = ConfigDict(arbitrary_types_allowed=True)

    db: Any
    user_id: str = "default"
    session_id: str | None = None
    k: int = 6
    score_threshold: float = 0.0
    include_proof: bool = False
    respect_abstention: bool = False

    def _to_document(self, hit: dict[str, Any]) -> Document:
        atom_id = str(hit.get("id", ""))
        metadata: dict[str, Any] = {
            "atom_id": atom_id,
            "score": hit.get("score"),
            "category": hit.get("category"),
            "source_id": hit.get("source_id"),
            "confidence": hit.get("confidence"),
            "retention": hit.get("retention"),
            "ts": hit.get("ts"),
        }
        if self.include_proof and atom_id:
            metadata["proof"] = self.db.get_proof(atom_id)
        return Document(page_content=str(hit.get("fact", "")), metadata=metadata)

    def _get_relevant_documents(
        self, query: str, *, run_manager: CallbackManagerForRetrieverRun
    ) -> list[Document]:
        # The threshold is applied here rather than passed as ``min_score``: the
        # engine validates that argument against [0, 1], and a caller asking for
        # "only confident hits" should not get a ValueError for typing 1.5.
        result = self.db.recall(
            query,
            n=self.k,
            user_id=self.user_id,
            session_id=self.session_id,
        )
        if self.respect_abstention and result.get("abstain_recommended"):
            return []
        documents = [
            self._to_document(hit)
            for hit in result.get("results", [])
            if float(hit.get("score") or 0.0) >= self.score_threshold
        ]
        return documents[: self.k]
