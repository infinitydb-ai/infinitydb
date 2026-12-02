"""LangChain chat history, stored in the same file as the memory engine.

``BaseChatMessageHistory`` is the interface LangChain's ``RunnableWithMessageHistory``
loads before a call and saves after it. Its message list has to be exact — the
same content, the same message type, the same order, every time — so history
rows live in their own table rather than being reconstructed from the engine's
extracted facts.

When ``index_messages`` is on (the default) each message is also written through
``InfinityDB.add()``, which means the file that replays a session can also be
asked what it knows about the user. The table stays the authoritative copy of
the conversation; recall is a derived view of it.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from typing import Any

from langchain_core.chat_history import BaseChatMessageHistory
from langchain_core.messages import BaseMessage, messages_from_dict, message_to_dict

from infinitydb import InfinityDB

# One row per message. ``ordinal`` is assigned inside a lock and is part of the
# primary key, so two writers on the same session append instead of overwriting
# and the replay order is the insert order, not a timestamp tie-break. Standard
# SQL on purpose: the same DDL runs on SQLite and on PostgreSQL.
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS lc_messages (
        session_id   TEXT NOT NULL,
        user_id      TEXT NOT NULL,
        ordinal      INTEGER NOT NULL,
        message_json TEXT NOT NULL,
        created_at   DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (session_id, user_id, ordinal)
    )
    """,
)


def _placeholder(conn: Any) -> str:
    """Pick the DB-API placeholder the engine's connection expects.

    SQLite is the default backend and the class wraps a ``sqlite3`` connection
    without naming it, so anything that is not recognisably psycopg gets ``?``.
    """
    name = f"{type(conn).__module__}.{type(conn).__qualname__}".lower()
    return "%s" if ("postgres" in name or "psycopg" in name) else "?"


def _speaker_for(message: BaseMessage) -> str:
    """The role prefix the engine's extraction reads from a raw turn."""
    if message.type == "human":
        return "User"
    if message.type == "ai":
        return "Assistant"
    return str(message.type).capitalize()


def _text_of(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    # Multimodal content is a list of parts; the engine takes text, so keep the
    # text parts and leave the rest to the history table, which stores it all.
    parts = [
        part if isinstance(part, str) else str(part.get("text", ""))
        for part in content
        if isinstance(part, (str, dict))
    ]
    return " ".join(part for part in parts if part)


class InfinityDBChatMessageHistory(BaseChatMessageHistory):
    """Chat history for one ``(user_id, session_id)`` pair in an InfinityDB file.

    Example:
        ```python
        from langchain_core.messages import AIMessage, HumanMessage
        from langchain_infinitydb import InfinityDBChatMessageHistory

        history = InfinityDBChatMessageHistory(
            db="agent_memory.db", user_id="alice", session_id="support-42"
        )
        history.add_messages([HumanMessage("I use Terraform on AWS.")])
        history.add_messages([AIMessage("Noted.")])
        assert len(history.messages) == 2
        ```

    Args:
        db: an open ``InfinityDB``, a path to open, or ``None`` to open
            ``db_path``.
        db_path: file to open when ``db`` is not a path or a handle.
        session_id: the conversation this history belongs to.
        user_id: the scope the engine writes facts to; recall for the same user
            returns them.
        index_messages: write each message through the engine so recall can find
            it. Turn it off to keep history and long-term memory separate.
    """

    def __init__(
        self,
        db: InfinityDB | str | None = None,
        *,
        db_path: str = "langchain_memory.db",
        session_id: str = "default",
        user_id: str = "default",
        index_messages: bool = True,
    ) -> None:
        if isinstance(db, str):
            self.db = InfinityDB(db)
        elif db is not None:
            self.db = db
        else:
            self.db = InfinityDB(db_path)
        self.session_id = session_id
        self.user_id = user_id
        self.index_messages = index_messages
        self._ph = _placeholder(self.db.conn)
        self._lock = threading.RLock()
        for statement in _SCHEMA:
            self.db.conn.execute(statement)
        self.db.conn.commit()

    # ------------------------------------------------------------------
    # BaseChatMessageHistory
    # ------------------------------------------------------------------

    @property
    def messages(self) -> list[BaseMessage]:
        """Every message for this session, oldest first."""
        with self._lock:
            rows = self.db.conn.execute(
                f"SELECT message_json FROM lc_messages"
                f" WHERE session_id = {self._ph} AND user_id = {self._ph}"
                f" ORDER BY ordinal ASC",
                (self.session_id, self.user_id),
            ).fetchall()
        return messages_from_dict([json.loads(row[0]) for row in rows])

    def add_messages(self, messages: Sequence[BaseMessage]) -> None:
        """Append messages: the table first, then the engine index."""
        if not messages:
            return
        with self._lock:
            row = self.db.conn.execute(
                f"SELECT MAX(ordinal) FROM lc_messages"
                f" WHERE session_id = {self._ph} AND user_id = {self._ph}",
                (self.session_id, self.user_id),
            ).fetchone()
            next_ordinal = 0 if row is None or row[0] is None else int(row[0]) + 1
            now = time.time()
            for offset, message in enumerate(messages):
                self.db.conn.execute(
                    f"INSERT INTO lc_messages"
                    f" (session_id, user_id, ordinal, message_json, created_at)"
                    f" VALUES ({self._ph}, {self._ph}, {self._ph}, {self._ph}, {self._ph})",
                    (
                        self.session_id,
                        self.user_id,
                        next_ordinal + offset,
                        json.dumps(message_to_dict(message)),
                        now,
                    ),
                )
            self.db.conn.commit()

        if not self.index_messages:
            return
        for message in messages:
            text = _text_of(message).strip()
            if not text:
                continue
            self.db.add(
                f"{_speaker_for(message)}: {text}",
                user_id=self.user_id,
                session_id=self.session_id,
            )

    def clear(self) -> None:
        """Delete this session's messages.

        The engine's long-term facts are left alone: ``clear()`` drops the
        conversation, not what the agent learned from it. Use
        ``db.delete_user(user_id)`` for a full erasure.
        """
        with self._lock:
            self.db.conn.execute(
                f"DELETE FROM lc_messages"
                f" WHERE session_id = {self._ph} AND user_id = {self._ph}",
                (self.session_id, self.user_id),
            )
            self.db.conn.commit()

    def close(self) -> None:
        """Close the engine. Only call this when you own the handle."""
        self.db.close()

    def __repr__(self) -> str:
        return (
            f"InfinityDBChatMessageHistory(user_id={self.user_id!r},"
            f" session_id={self.session_id!r}, db={self.db.db_path!r})"
        )
