"""Chat history behaviour, tested against real langchain-core messages."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from infinitydb import InfinityDB
from langchain_infinitydb import InfinityDBChatMessageHistory


@pytest.fixture()
def db(tmp_path):
    engine = InfinityDB(str(tmp_path / "memory.db"))
    yield engine
    engine.close()


def _history(db, session_id="s1", user_id="u1", **kwargs):
    kwargs.setdefault("index_messages", False)
    return InfinityDBChatMessageHistory(
        db, session_id=session_id, user_id=user_id, **kwargs
    )


def test_messages_round_trip_type_and_order(db):
    history = _history(db)
    sent = [
        SystemMessage("You are terse."),
        HumanMessage("I use Terraform on AWS."),
        AIMessage("Noted."),
        HumanMessage("We are moving to Kubernetes."),
    ]
    history.add_messages(sent)

    got = history.messages
    assert [message.type for message in got] == [message.type for message in sent]
    assert [message.content for message in got] == [message.content for message in sent]


def test_bulk_and_single_adds_keep_order(db):
    history = _history(db)
    history.add_messages([HumanMessage("first")])
    history.add_message(AIMessage("second"))
    history.add_messages([HumanMessage("third")])

    assert [message.content for message in history.messages] == [
        "first",
        "second",
        "third",
    ]


def test_sessions_do_not_share_history(db):
    one = _history(db, session_id="s1")
    two = _history(db, session_id="s2")
    one.add_messages([HumanMessage("only in s1")])

    assert [m.content for m in one.messages] == ["only in s1"]
    assert two.messages == []


def test_users_in_the_same_session_do_not_share_history(db):
    alice = _history(db, session_id="s1", user_id="alice")
    bob = _history(db, session_id="s1", user_id="bob")
    alice.add_messages([HumanMessage("alice only")])

    assert [m.content for m in alice.messages] == ["alice only"]
    assert bob.messages == []


def test_history_survives_reopening_the_file(tmp_path):
    path = str(tmp_path / "persist.db")
    first = InfinityDBChatMessageHistory(
        InfinityDB(path), session_id="s1", user_id="u1", index_messages=False
    )
    first.add_messages([HumanMessage("remember this"), AIMessage("remembered")])
    first.close()

    second = InfinityDBChatMessageHistory(
        InfinityDB(path), session_id="s1", user_id="u1", index_messages=False
    )
    try:
        assert [m.content for m in second.messages] == ["remember this", "remembered"]
    finally:
        second.close()


def test_clear_drops_the_session_only(db):
    keep = _history(db, session_id="keep")
    drop = _history(db, session_id="drop")
    keep.add_messages([HumanMessage("stays")])
    drop.add_messages([HumanMessage("goes")])

    drop.clear()

    assert drop.messages == []
    assert [m.content for m in keep.messages] == ["stays"]


def test_indexing_makes_history_recallable(db):
    history = _history(db, index_messages=True)
    history.add_messages(
        [HumanMessage("I manage cloud infrastructure in Frankfurt and we use Terraform and Go.")]
    )

    recalled = db.recall("which tools do we use", user_id="u1")
    facts = " ".join(hit["fact"] for hit in recalled["results"])
    assert "Terraform" in facts


def test_indexing_off_keeps_history_out_of_recall(db):
    history = _history(db, index_messages=False)
    history.add_messages([HumanMessage("I manage cloud infrastructure in Frankfurt and use Go.")])

    recalled = db.recall("which tools do we use", user_id="u1")
    assert recalled["results"] == []


def test_a_path_string_opens_the_file(tmp_path):
    path = str(tmp_path / "string.db")
    history = InfinityDBChatMessageHistory(
        path, session_id="s1", user_id="u1", index_messages=False
    )
    try:
        history.add_messages([HumanMessage("opened from a path")])
        assert [m.content for m in history.messages] == ["opened from a path"]
    finally:
        history.close()
