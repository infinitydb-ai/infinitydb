"""Tests for the embedded Rust engine client (rust/infinity-engine)."""

from __future__ import annotations

import sqlite3
import struct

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
