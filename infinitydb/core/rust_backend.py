"""Legacy-facade backend over the Rust unified engine (``backend="rust"``).

``InfinityDB(path, backend="rust")`` returns a :class:`RustBackend` when the
``infinity-engine`` shared library is built. It keeps the calls most programs
use (``add``, ``recall``, legacy ``put``/``get``/``delete``, ``stats``,
``close``) and refuses the L0-L6 graph features it does not implement instead
of silently returning a different answer.

The Rust engine stores flat records with BM25 + optional SQ8 vector and a
key-value state map. It does not extract atoms, build episodes, keep personas,
policies or proof chains. Use ``backend="python"`` (the default) for those.
"""

from __future__ import annotations

from typing import Any

from infinitydb.core.engine import Memory
from infinitydb.rust_engine import RustInfinityDB, engine_library_available

_LEGACY_TENANT = "legacy"
_LEGACY_SESSION = "default"


class RustBackend:
    """``InfinityDB``-shaped facade backed by :class:`RustInfinityDB`."""

    backend = "rust"

    def __init__(self, db_path: str = ":memory:", *, max_ram_mb: int = 256) -> None:
        self.db_path = str(db_path)
        self._engine = RustInfinityDB(db_path, max_ram_mb=max_ram_mb)

    def close(self) -> None:
        self._engine.close()

    def __enter__(self) -> RustBackend:  # noqa: PYI034
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- core memory ------------------------------------------------------

    def add(
        self,
        conversation: str,
        user_id: str = "default",
        session_id: str | None = None,
        importance: float = 0.9,
        ts: float | None = None,
        auto_supersede: bool = True,
        extractor: Any = None,
        normalise_dates: bool = False,
        recorded_at: float | None = None,
        acl: Any = None,
        agent_roles: list[str] | None = None,
    ) -> str:
        """Store one record for ``user_id`` and return its record id.

        ``importance`` and ``auto_supersede`` are accepted for call compatibility
        and have no effect: the flat store has no importance weight and no fact
        graph to supersede. ``ts`` becomes the record's ``created_at``.
        """
        del importance, auto_supersede
        if extractor is not None or acl is not None or agent_roles is not None:
            raise NotImplementedError(
                "backend='rust' does not implement extractor, acl or agent_roles; "
                "use backend='python'"
            )
        if normalise_dates:
            raise NotImplementedError("backend='rust' does not implement normalise_dates")
        if recorded_at is not None:
            raise NotImplementedError("backend='rust' does not implement recorded_at")
        record = self._engine.add_memory(
            conversation,
            tenant=user_id or "default",
            session=session_id,
            created_at=ts,
        )
        return str(record["external_id"])

    def recall(
        self,
        query: str,
        n: int = 5,
        user_id: str | None = None,
        session_id: str | None = None,
        budget_tokens: int | None = None,
        include_policies: bool = True,
        reinforce: bool = True,
        **options: Any,
    ) -> dict[str, Any]:
        """BM25 (and vector, when stored) search over the tenant's records."""
        del reinforce  # the flat engine keeps no reinforcement counters
        active = sorted(
            name
            for name, value in options.items()
            if value is not None and value is not False
        )
        if active:
            names = ", ".join(active)
            raise NotImplementedError(
                f"backend='rust' does not implement recall option(s): {names}"
            )
        response = self._engine.search(
            query,
            tenant=user_id or "default",
            session=session_id,
            limit=n,
            budget_tokens=budget_tokens,
        )
        results = [
            {
                "id": item["external_id"],
                "fact": item["content"],
                "score": item["score"],
                "ts": item["created_at"],
                "kind": item["kind"],
                "bm25_rank": item.get("bm25_rank"),
                "vector_rank": item.get("vector_rank"),
            }
            for item in response["results"]
        ]
        reply: dict[str, Any] = {
            "results": results,
            "policies": [],
            "mode": response["mode"],
            "backend": "rust",
        }
        if not include_policies:
            reply.pop("policies")
        return reply

    def delete_user(self, user_id: str) -> dict[str, Any]:
        """Delete every record and state entry for one tenant."""
        return self._engine.delete_tenant(user_id)

    # -- legacy key-value memory -----------------------------------------

    def put(self, key: str, content: str) -> Memory:
        """Persist a key-value memory and index it like the legacy ``put``."""
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key cannot be empty")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content cannot be empty")
        memory = Memory(key=key, content=content)
        self._engine.set_state(
            key,
            {"content": content, "created_at": memory.created_at},
            tenant=_LEGACY_TENANT,
            session=_LEGACY_SESSION,
        )
        self._engine.add_memory(
            f"Memory key {key}: {content}",
            memory_id=f"legacy:{key}",
            tenant=_LEGACY_TENANT,
            session=_LEGACY_SESSION,
        )
        return memory

    def get(self, key: str) -> Memory | None:
        value = self._engine.get_state(key, tenant=_LEGACY_TENANT, session=_LEGACY_SESSION)
        if value is None:
            return None
        return Memory(key=key, content=value["content"], created_at=value["created_at"])

    def delete(self, key: str) -> bool:
        removed = self._engine.delete_state(
            key, tenant=_LEGACY_TENANT, session=_LEGACY_SESSION
        )
        self._engine.delete_memory(f"legacy:{key}", tenant=_LEGACY_TENANT)
        return removed

    def __len__(self) -> int:
        return len(self._engine.list_state(tenant=_LEGACY_TENANT))

    # -- inspection -------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        stats = dict(self._engine.stats())
        stats["backend"] = "rust"
        return stats

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotImplementedError(
            f"backend='rust' does not implement InfinityDB.{name}; use backend='python'"
        )


def open_rust_backend(
    db_path: str = ":memory:", *, max_ram_mb: int = 256
) -> RustBackend | None:
    """Return a :class:`RustBackend`, or ``None`` when the library is not built."""
    if not engine_library_available():
        return None
    return RustBackend(db_path, max_ram_mb=max_ram_mb)
