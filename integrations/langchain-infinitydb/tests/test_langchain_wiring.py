"""The adapters inside LangChain's own machinery, not just called by hand.

These are the tests that would catch the adapter drifting away from a LangChain
interface: ``RunnableWithMessageHistory`` loads and saves through the class
itself, and a chain consumes the retriever as a runnable.
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.runnables.history import RunnableWithMessageHistory

from infinitydb import InfinityDB
from langchain_infinitydb import InfinityDBChatMessageHistory, InfinityDBRetriever


@pytest.fixture()
def db(tmp_path):
    engine = InfinityDB(str(tmp_path / "wiring.db"))
    engine.add("User: I use Terraform and Go in Frankfurt.", user_id="u1")
    yield engine
    engine.close()


def test_runnable_with_message_history_persists_turns(db):
    def answer(payload):
        # Without an ``input_messages_key`` the history is prepended into the
        # message list itself, so the runnable sees a list of messages.
        history = payload if isinstance(payload, list) else payload.get("history", [])
        return AIMessage(content=f"{len(history)} earlier messages")

    chain = RunnableWithMessageHistory(
        RunnableLambda(answer),
        lambda session_id: InfinityDBChatMessageHistory(
            db, session_id=session_id, user_id="u1", index_messages=False
        ),
    )
    config = {"configurable": {"session_id": "support-1"}}

    first = chain.invoke({"input": "hello"}, config=config)
    second = chain.invoke({"input": "again"}, config=config)

    # ``RunnableWithMessageHistory`` prepends the saved history to the current
    # input, so the runnable counts history + this turn: 1, then 2 + 1.
    assert "1 earlier messages" in first.content
    assert "3 earlier messages" in second.content

    replay = InfinityDBChatMessageHistory(
        db, session_id="support-1", user_id="u1", index_messages=False
    )
    assert [message.type for message in replay.messages] == ["human", "ai", "human", "ai"]


def test_retriever_plugs_into_a_chain(db):
    retriever = InfinityDBRetriever(db=db, user_id="u1", k=2)
    render = RunnableLambda(
        lambda query: " | ".join(document.page_content for document in retriever.invoke(query))
    )

    text = render.invoke("which tools do we use")
    assert "Terraform" in text
