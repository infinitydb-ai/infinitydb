"""Tests for the embedded Rust engine client (rust/infinity-engine)."""

from __future__ import annotations

import sqlite3
import struct
import time

import pytest

from infinitydb.rust_engine import (
    RustEngineError,
    RustInfinityDB,
    engine_library_available,
)

pytestmark = pytest.mark.skipif(
    not engine_library_available(),
    reason="rust infinity-engine library not built (cargo build --release)",
)


def test_embedded_default_memory_budget_is_64_mb():
    with RustInfinityDB(":memory:") as engine:
        assert engine.stats()["max_ram_mb"] == 64


def test_embedded_add_search_and_stats(tmp_path):
    db = tmp_path / "engine.sqlite"
    with RustInfinityDB(db, max_ram_mb=64) as engine:
        first = engine.add_memory(
            "The customer asked for a credit decision review",
            memory_id="m1",
            tenant="alice",
            session="s1",
        )
        engine.add_memory("Invoice paid late in March", tenant="alice", session="s1")
        engine.add_memory("Another tenant's credit note", tenant="bob")

        assert first["external_id"] == "m1"
        assert first["tenant"] == "alice"
        assert first["has_vector"] is False

        response = engine.search("credit decision", tenant="alice", session="s1")
        assert response["mode"] == "lexical"
        assert [r["external_id"] for r in response["results"]] == ["m1"]
        assert response["results"][0]["bm25_rank"] == 1

        stats = engine.stats()
        assert stats["records"] == 3
        assert stats["postings"] > 0
        assert stats["engine"] == "infinity-engine"


def test_embedded_hybrid_vector_search(tmp_path):
    db = tmp_path / "vectors.sqlite"
    with RustInfinityDB(db, max_ram_mb=64) as engine:
        engine.add_memory(
            "quarterly revenue report",
            memory_id="alpha",
            tenant="t",
            vector=[1.0, 0.0, 0.0],
        )
        engine.add_memory(
            "the cat sat on the mat",
            memory_id="beta",
            tenant="t",
            vector=[0.0, 1.0, 0.0],
        )
        response = engine.search(
            "cat", vector=[0.0, 1.0, 0.0], tenant="t"
        )
        assert response["mode"] == "hybrid"
        top = response["results"][0]
        assert top["external_id"] == "beta"
        assert top["bm25_rank"] == 1
        assert top["vector_rank"] == 1
        assert top["vector_score"] > 0.99

        assert engine.stats()["vectors"] == 2
        assert engine.delete_memory("beta", tenant="t") is True
        assert engine.delete_memory("beta", tenant="t") is False


def test_embedded_state_roundtrip_and_ttl(tmp_path):
    db = tmp_path / "state.sqlite"
    with RustInfinityDB(db, max_ram_mb=64) as engine:
        engine.set_state("cursor", {"page": 4}, tenant="t", session="s")
        assert engine.get_state("cursor", tenant="t", session="s") == {"page": 4}
        assert engine.get_state("cursor", tenant="t", session="other") is None

        engine.set_state("ephemeral", "bye", tenant="t", session="s", ttl_seconds=-1)
        assert engine.get_state("ephemeral", tenant="t", session="s") is None

        assert engine.delete_state("cursor", tenant="t", session="s") is True
        assert engine.get_state("cursor", tenant="t", session="s") is None

        namespaces = engine.namespaces()
        assert namespaces["tenants"][0]["tenant"] == "t"


def test_embedded_import_legacy_store(tmp_path):
    legacy_path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(legacy_path)
    conn.executescript(
        """
        CREATE TABLE l1_atoms (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, fact TEXT NOT NULL,
            category TEXT NOT NULL, source_id TEXT NOT NULL,
            importance REAL NOT NULL, ts REAL NOT NULL
        );
        CREATE TABLE l1_turn_windows (
            atom_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT,
            seq INTEGER NOT NULL, turn_text TEXT NOT NULL,
            window_text TEXT NOT NULL, ts REAL NOT NULL
        );
        CREATE TABLE l2_vectors (
            model TEXT NOT NULL, window_rowid INTEGER NOT NULL,
            dim INTEGER NOT NULL, vec BLOB NOT NULL,
            PRIMARY KEY (model, window_rowid)
        );
        CREATE TABLE legacy_memories (
            memory_key TEXT PRIMARY KEY, content TEXT NOT NULL, created_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO l1_atoms VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("atom-1", "u1", "Patient is allergic to penicillin", "health", "src1", 0.9, 100.0),
    )
    conn.execute(
        "INSERT INTO l1_turn_windows VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("turn-1", "u1", "session-1", 1, "I am allergic to penicillin", "I am allergic", 50.0),
    )
    conn.execute(
        "INSERT INTO l2_vectors VALUES (?, ?, ?, ?)",
        ("mini", 1, 3, struct.pack("<3f", 1.0, 0.0, 0.0)),
    )
    conn.execute(
        "INSERT INTO legacy_memories VALUES (?, ?, ?)",
        ("pref", "likes tea", "2026-01-01T00:00:00"),
    )
    conn.commit()
    conn.close()

    with RustInfinityDB(tmp_path / "unified.sqlite", max_ram_mb=64) as engine:
        report = engine.import_legacy(legacy_path)
        assert report["atoms_imported"] == 1
        assert report["turns_imported"] == 1
        assert report["vectors_imported"] == 1
        assert report["kv_imported"] == 1
        assert report["verified"] is True
        assert report["archived_to"] is None

        response = engine.search(
            "penicillin", vector=[1.0, 0.0, 0.0], tenant="u1"
        )
        kinds = {r["kind"] for r in response["results"]}
        assert kinds == {"memory", "turn"}
        turn = next(r for r in response["results"] if r["kind"] == "turn")
        assert turn["vector_score"] > 0.99
        assert turn["session"] == "session-1"
        assert engine.get_state("pref", tenant="default", session="legacy") == {
            "content": "likes tea",
            "created_at": "2026-01-01T00:00:00",
        }

        again = engine.import_legacy(legacy_path, archive=True)
        assert again["atoms_imported"] == 0
        assert again["atoms_skipped"] == 1
        assert again["verified"] is True
        assert again["archived_to"].endswith(".imported.bak")
        assert not legacy_path.exists()
        assert engine.stats()["records"] == 2


def test_missing_library_or_bad_path_raises(tmp_path):
    with pytest.raises(RustEngineError):
        RustInfinityDB(tmp_path / "no-such-dir" / "engine.sqlite")


def test_embedded_and_remote_are_mutually_exclusive():
    with pytest.raises(ValueError):
        RustInfinityDB("a.sqlite", url="http://localhost:8080")
    with pytest.raises(ValueError):
        RustInfinityDB()


def test_infinitydb_backend_rust_facade(tmp_path):
    from infinitydb import InfinityDB
    from infinitydb.core.rust_backend import RustBackend

    db = InfinityDB(tmp_path / "facade.sqlite", backend="rust")
    assert isinstance(db, RustBackend)
    try:
        record_id = db.add(
            "I prefer refund policy checks in Python",
            user_id="alice",
            session_id="s1",
            ts=1700000000.0,
        )
        assert isinstance(record_id, str) and record_id
        other = db.add("Another tenant's refund note", user_id="bob")
        assert other != record_id

        reply = db.recall("refund policy", user_id="alice", n=3)
        assert reply["backend"] == "rust"
        assert reply["policies"] == []
        assert [item["id"] for item in reply["results"]] == [record_id]
        assert reply["results"][0]["fact"] == "I prefer refund policy checks in Python"
        assert reply["results"][0]["ts"] == 1700000000.0
        assert db.recall("refund", user_id="carol")["results"] == []

        with pytest.raises(NotImplementedError):
            db.recall("refund", user_id="alice", as_of=1700000001.0)
        with pytest.raises(NotImplementedError):
            db.recall("refund", user_id="alice", dense=(lambda texts: [], "m", 1.0))
        with pytest.raises(NotImplementedError):
            db.add("text", extractor=lambda t: [])
        with pytest.raises(NotImplementedError):
            db.get_persona("alice")

        memory = db.put("pref", "likes tea")
        assert memory.key == "pref"
        assert db.get("pref").content == "likes tea"
        assert len(db) == 1
        assert db.delete("pref") is True
        assert db.get("pref") is None
        assert len(db) == 0

        stats = db.stats()
        assert stats["backend"] == "rust"
        assert stats["records"] == 2  # the two adds; the put index record was deleted

        removed = db.delete_user("alice")
        assert removed["records_deleted"] >= 1
        assert db.recall("refund", user_id="alice")["results"] == []
    finally:
        db.close()


def test_langgraph_store_backend_rust(tmp_path):
    pytest.importorskip("langgraph.store.base")
    from infinitydb.integrations.langgraph import (
        InfinityDBStore,
        RustInfinityDBStore,
    )

    store = InfinityDBStore(db_path=tmp_path / "lg_rust.db", backend="rust")
    assert isinstance(store, RustInfinityDBStore)
    try:
        ns_alice = ("acme", "user_alice", "preferences")
        ns_bob = ("acme", "user_bob", "preferences")
        store.put(ns_alice, "diet", {"rule": "Vegetarian, allergic to peanuts", "priority": 1})
        store.put(ns_alice, "editor", {"rule": "Uses Neovim with Rust analyzer", "priority": 2})
        store.put(ns_bob, "diet", {"rule": "Eats steak every Friday", "priority": 1})

        item = store.get(ns_alice, "diet")
        assert item is not None
        assert item.value["rule"] == "Vegetarian, allergic to peanuts"
        assert item.namespace == ns_alice

        hits = store.search(
            ("acme", "user_alice"), query="peanut allergy dietary restriction", limit=5
        )
        assert len(hits) >= 1
        assert all(hit.namespace == ns_alice for hit in hits)

        filtered = store.search(
            ("acme", "user_alice"),
            query="Neovim Rust",
            filter={"priority": {"$gte": 2}},
        )
        assert [hit.key for hit in filtered] == ["editor"]

        assert store.list_namespaces(prefix=("acme",), max_depth=2) == [
            ("acme", "user_alice"),
            ("acme", "user_bob"),
        ]

        # Re-put updates the indexed text instead of duplicating it.
        store.put(ns_alice, "editor", {"rule": "Uses VS Code with Python", "priority": 2})
        assert [hit.key for hit in store.search(("acme", "user_alice"), query="Neovim")] == []
        assert [hit.key for hit in store.search(("acme", "user_alice"), query="Python")] == [
            "editor"
        ]

        store.put(ns_alice, "editor", None)
        assert store.get(ns_alice, "editor") is None
        assert [hit.key for hit in store.search(("acme", "user_alice"), query="Python")] == []

        # TTL shorter than one second, with refresh on read.
        ns_ttl = ("org", "ttl")
        store.put(ns_ttl, "short", {"v": 1}, ttl=0.002)
        assert store.get(ns_ttl, "short") is not None
        assert store.get(ns_ttl, "short", refresh_ttl=True) is not None
        time.sleep(0.2)
        assert store.get(ns_ttl, "short") is None
        assert store.list_namespaces(prefix=("org",), max_depth=2) == []
    finally:
        store.close()


def test_mcp_server_uses_rust_backend_when_env_set(tmp_path):
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    env["INFINITYDB_BACKEND"] = "rust"
    env["INFINITYDB_PATH"] = str(tmp_path / "mcp.sqlite")
    code = (
        "import json\n"
        "from infinitydb import mcp_server\n"
        "print(json.dumps(type(mcp_server.db).__name__))\n"
        "add = mcp_server.handle_request({'jsonrpc':'2.0','id':1,'method':'tools/call',"
        "'params':{'name':'add_memory','arguments':{'content':'I prefer refund policy checks in Python','user_id':'alice'}}})\n"
        "recall = mcp_server.handle_request({'jsonrpc':'2.0','id':2,'method':'tools/call',"
        "'params':{'name':'recall_memory','arguments':{'query':'refund policy','user_id':'alice'}}})\n"
        "forget = mcp_server.handle_request({'jsonrpc':'2.0','id':3,'method':'tools/call',"
        "'params':{'name':'forget','arguments':{'user_id':'alice','confirm':True}}})\n"
        "print(json.dumps({'add': add, 'recall': recall, 'forget': forget}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = completed.stdout.strip().splitlines()
    assert lines[0] == '"RustBackend"'
    payload = json.loads(lines[1])
    assert "refund policy" in payload["recall"]["result"]["content"][0]["text"]
    assert payload["forget"]["result"]["content"][0]["text"]


def test_list_state_prefix_filters(tmp_path):
    with RustInfinityDB(tmp_path / "state.sqlite", max_ram_mb=64) as engine:
        engine.set_state("diet", {"v": 1}, tenant="lg", session="/acme/alice")
        engine.set_state("editor", {"v": 2}, tenant="lg", session="/acme/alice")
        engine.set_state("diet", {"v": 3}, tenant="lg", session="/acme/bob")
        engine.set_state("gone", {"v": 4}, tenant="lg", session="/acme/alice", ttl_seconds=-1)

        alice = engine.list_state(tenant="lg", session_prefix="/acme/alice")
        assert [entry["key"] for entry in alice] == ["diet", "editor"]
        assert [
            entry["key"]
            for entry in engine.list_state(
                tenant="lg", session_prefix="/acme/alice", key_prefix="ed"
            )
        ] == ["editor"]
        assert len(engine.list_state(tenant="lg", session_prefix="/acme")) == 3
        assert len(engine.list_state(tenant="lg", session_prefix="/")) == 3
        entry = engine.get_state_entry("diet", tenant="lg", session="/acme/alice")
        assert entry["value"] == {"v": 1}
        assert entry["updated_at"] > 0
