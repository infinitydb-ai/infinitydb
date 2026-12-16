"""Client for the Rust ``infinity-engine`` (``rust/infinity-engine``).

Two modes share one API:

* **Embedded**: ``RustInfinityDB(path="./agent.db")`` loads the compiled
  ``libinfinity_engine`` shared library into this process through ``ctypes``
  and calls it directly. No server, no socket.
* **Networked**: ``RustInfinityDB(url="http://localhost:8080", api_key="...")``
  talks to ``infinitydb-engine serve`` over HTTP with the standard library only.

Library discovery order: ``INFINITYDB_ENGINE_LIB``, the native library
bundled in an installed wheel (``infinitydb/_native/``), then the build output
of ``cargo build --release`` inside ``rust/infinity-engine``.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_LIB_NAMES = ("libinfinity_engine.so", "libinfinity_engine.dylib", "infinity_engine.dll")
_LIB: ctypes.CDLL | None = None


class RustEngineError(RuntimeError):
    """The engine refused the call."""


def _candidate_libraries() -> Iterator[Path]:
    env = os.environ.get("INFINITYDB_ENGINE_LIB")
    if env:
        yield Path(env)
    package = Path(__file__).resolve().parent
    for name in _LIB_NAMES:
        yield package / "_native" / name
    root = package.parent
    for sub in ("release", "debug"):
        directory = root / "rust" / "infinity-engine" / "target" / sub
        for name in _LIB_NAMES:
            yield directory / name


def engine_library_path() -> Path | None:
    """Return the first existing engine library, or ``None``."""
    for candidate in _candidate_libraries():
        if candidate.is_file():
            return candidate
    return None


def engine_library_available() -> bool:
    return engine_library_path() is not None


def _load_library() -> ctypes.CDLL:
    global _LIB
    if _LIB is not None:
        return _LIB
    path = engine_library_path()
    if path is None:
        raise RustEngineError(
            "infinity-engine library not found; run `cargo build --release` in "
            "rust/infinity-engine or set INFINITYDB_ENGINE_LIB"
        )
    lib = ctypes.CDLL(str(path))
    lib.infinitydb_engine_open.argtypes = [ctypes.c_char_p, ctypes.c_uint32]
    lib.infinitydb_engine_open.restype = ctypes.c_void_p
    lib.infinitydb_engine_call.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.infinitydb_engine_call.restype = ctypes.c_void_p
    lib.infinitydb_engine_free_string.argtypes = [ctypes.c_void_p]
    lib.infinitydb_engine_free_string.restype = None
    lib.infinitydb_engine_close.argtypes = [ctypes.c_void_p]
    lib.infinitydb_engine_close.restype = None
    _LIB = lib
    return lib


class RustInfinityDB:
    """Unified engine client: state, BM25 and SQ8 vectors in one store."""

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        max_ram_mb: int = 256,
        url: str | None = None,
        api_key: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        if url is not None and path is not None:
            raise ValueError("pass either path (embedded) or url (networked), not both")
        if url is None and path is None:
            raise ValueError("pass path (embedded) or url (networked)")

        self._path = str(path) if path is not None else None
        self._url = url.rstrip("/") if url is not None else None
        self._api_key = api_key
        self._timeout = timeout
        self._handle: int | None = None
        self._lib: ctypes.CDLL | None = None

        if self._url is None:
            lib = _load_library()
            handle = lib.infinitydb_engine_open(self._path.encode("utf-8"), int(max_ram_mb))
            if not handle:
                raise RustEngineError(f"cannot open engine at {self._path}")
            self._lib = lib
            self._handle = handle

    # -- plumbing ---------------------------------------------------------

    @property
    def embedded(self) -> bool:
        return self._url is None

    def close(self) -> None:
        if self._handle is not None and self._lib is not None:
            self._lib.infinitydb_engine_close(self._handle)
            self._handle = None

    def __enter__(self) -> RustInfinityDB:  # noqa: PYI034
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def _call_embedded(self, method: str, **params: Any) -> Any:
        if self._handle is None or self._lib is None:
            raise RustEngineError("engine is closed")
        request = json.dumps({"method": method, "params": params}).encode("utf-8")
        pointer = self._lib.infinitydb_engine_call(self._handle, request)
        if not pointer:
            raise RustEngineError("engine returned no response")
        try:
            raw = ctypes.cast(pointer, ctypes.c_char_p).value or b"{}"
        finally:
            self._lib.infinitydb_engine_free_string(pointer)
        response = json.loads(raw.decode("utf-8"))
        if not response.get("ok"):
            raise RustEngineError(response.get("error", "unknown engine error"))
        return response.get("result")

    def _call_remote(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
    ) -> Any:
        if self._url is None:
            raise RustEngineError("client is not in networked mode")
        url = f"{self._url}{path}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise RustEngineError(f"engine returned HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RustEngineError(f"cannot reach engine at {self._url}: {exc.reason}") from exc
        if not payload:
            return None
        return json.loads(payload.decode("utf-8"))

    # -- memory -----------------------------------------------------------

    def add_memory(
        self,
        content: str,
        *,
        memory_id: str | None = None,
        tenant: str | None = None,
        session: str | None = None,
        kind: str | None = None,
        ttl_seconds: int | None = None,
        vector: list[float] | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"content": content}
        for key, value in (
            ("memory_id", memory_id),
            ("tenant", tenant),
            ("session", session),
            ("kind", kind),
            ("ttl_seconds", ttl_seconds),
            ("vector", vector),
            ("created_at", created_at),
        ):
            if value is not None:
                params[key] = value
        if self.embedded:
            return self._call_embedded("add_memory", **params)
        reply = self._call_remote("POST", "/v1/memories", body=params)
        return reply["record"]

    def search(
        self,
        query: str | None = None,
        *,
        vector: list[float] | None = None,
        tenant: str | None = None,
        session: str | None = None,
        kind: str | None = None,
        limit: int = 5,
        budget_tokens: int | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        for key, value in (
            ("query", query),
            ("vector", vector),
            ("tenant", tenant),
            ("session", session),
            ("kind", kind),
            ("budget_tokens", budget_tokens),
            ("mode", mode),
        ):
            if value is not None:
                params[key] = value
        if self.embedded:
            return self._call_embedded("search", **params)
        return self._call_remote("POST", "/v1/search", body=params)

    def delete_memory(self, memory_id: str, *, tenant: str | None = None) -> bool:
        if self.embedded:
            result = self._call_embedded(
                "delete_memory", id=memory_id, tenant=tenant
            )
            return bool(result["deleted"])
        suffix = f"?tenant={urllib.parse.quote(tenant)}" if tenant else ""
        reply = self._call_remote(
            "DELETE", f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}{suffix}"
        )
        return bool(reply["deleted"])

    # -- state ------------------------------------------------------------

    def set_state(
        self,
        key: str,
        value: Any,
        *,
        tenant: str = "default",
        session: str = "default",
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "tenant": tenant,
            "session": session,
            "key": key,
            "value": value,
        }
        if ttl_seconds is not None:
            params["ttl_seconds"] = ttl_seconds
        if self.embedded:
            return self._call_embedded("set_state", **params)["entry"]
        return self._call_remote("PUT", "/v1/state", body=params)["entry"]

    def get_state(
        self, key: str, *, tenant: str = "default", session: str = "default"
    ) -> Any:
        if self.embedded:
            result = self._call_embedded(
                "get_state", tenant=tenant, session=session, key=key
            )
            entry = result["entry"]
            return None if entry is None else entry["value"]
        quoted = "/".join(
            urllib.parse.quote(part, safe="") for part in (tenant, session, key)
        )
        reply = self._call_remote("GET", f"/v1/state/{quoted}")
        entry = reply["entry"]
        return None if entry is None else entry["value"]

    def get_state_entry(
        self, key: str, *, tenant: str = "default", session: str = "default"
    ) -> dict[str, Any] | None:
        """The full state entry (value, updated_at, expires_at), or ``None``."""
        if self.embedded:
            return self._call_embedded(
                "get_state", tenant=tenant, session=session, key=key
            )["entry"]
        quoted = "/".join(
            urllib.parse.quote(part, safe="") for part in (tenant, session, key)
        )
        return self._call_remote("GET", f"/v1/state/{quoted}")["entry"]

    def list_state(
        self,
        *,
        tenant: str = "default",
        session_prefix: str | None = None,
        key_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        """Live state entries for one tenant, filtered by session/key prefix."""
        if self.embedded:
            result = self._call_embedded(
                "list_state",
                tenant=tenant,
                session_prefix=session_prefix,
                key_prefix=key_prefix,
            )
            return result["entries"]
        query: dict[str, str] = {"tenant": tenant}
        if session_prefix is not None:
            query["session_prefix"] = session_prefix
        if key_prefix is not None:
            query["key_prefix"] = key_prefix
        suffix = urllib.parse.urlencode(query)
        return self._call_remote("GET", f"/v1/state?{suffix}")["entries"]

    def delete_tenant(self, tenant: str) -> dict[str, Any]:
        """Delete every record and state entry for one tenant (embedded only)."""
        if not self.embedded:
            raise NotImplementedError("delete_tenant is available in embedded mode only")
        return self._call_embedded("delete_tenant", tenant=tenant)

    def delete_state(
        self, key: str, *, tenant: str = "default", session: str = "default"
    ) -> bool:
        if self.embedded:
            result = self._call_embedded(
                "delete_state", tenant=tenant, session=session, key=key
            )
            return bool(result["deleted"])
        quoted = "/".join(
            urllib.parse.quote(part, safe="") for part in (tenant, session, key)
        )
        reply = self._call_remote("DELETE", f"/v1/state/{quoted}")
        return bool(reply["deleted"])

    # -- inspection -------------------------------------------------------

    def namespaces(self) -> dict[str, Any]:
        if self.embedded:
            return self._call_embedded("namespaces")
        return self._call_remote("GET", "/v1/namespaces")

    def stats(self) -> dict[str, Any]:
        if self.embedded:
            return self._call_embedded("stats")
        return self._call_remote("GET", "/v1/stats")

    def prune_expired(self) -> int:
        if not self.embedded:
            raise NotImplementedError("prune_expired is available in embedded mode only")
        return int(self._call_embedded("prune_expired")["pruned"])

    def import_legacy(self, legacy_path: str | os.PathLike[str], *, archive: bool = False) -> dict[str, Any]:
        """Import an InfinityDB Python SQLite store into this unified store (embedded only)."""
        if not self.embedded:
            raise NotImplementedError("import_legacy is available in embedded mode only")
        return self._call_embedded(
            "import_legacy", legacy_path=str(legacy_path), archive=archive
        )
