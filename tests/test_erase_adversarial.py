"""Adversarial deletion tests: try to get an erased fact back out.

Each test writes a unique canary token for one user, calls the product's erase
path, then tries to recover the token through one path: API recall, a raw SQL
table, an FTS index, a derived table, the database file, the write-ahead log, a
backup restore, or a restored keyring.

A passing test means that path did not give the fact back. Every path below is
an active check; no path is marked as an expected failure.

Run one path::

    pytest tests/test_erase_adversarial.py
    pytest tests/test_erase_adversarial.py -rxX
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from infinitydb import audit
from infinitydb.core.engine import InfinityDB
from infinitydb.storage import FactAtom, SqliteStorage, TurnRecord

SECRET = "ZEBRA4471QUARTZ"
DIALOGUE = f"Alice: I live in Berlin and my card ends in {SECRET}."
WORK_AT = f"Alice: I work at {SECRET}."
BOB = "Bob: I live in Oslo."


# -- helpers ---------------------------------------------------------------


def _seed_core(tmp_path: Path, **kwargs) -> InfinityDB:
    db = InfinityDB(str(tmp_path / "core.db"), **kwargs)
    db.add(DIALOGUE, user_id="alice", session_id="s1")
    db.add(BOB, user_id="bob", session_id="s2")
    return db


def _atom_with_secret(db: InfinityDB) -> str:
    row = db.conn.execute(
        "SELECT id FROM l1_atoms WHERE user_id = 'alice' AND fact LIKE ?",
        (f"%{SECRET}%",),
    ).fetchone()
    assert row is not None, "seed did not store the canary in l1_atoms"
    return row[0]


def _table_rows_with_secret(path: Path, token: str = SECRET) -> list[tuple[str, str]]:
    conn = sqlite3.connect(path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        ]
        hits: list[tuple[str, str]] = []
        for table in tables:
            try:
                rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                if token in str(row):
                    hits.append((table, str(row)[:160]))
        return hits
    finally:
        conn.close()


def _files_with_bytes(directory: Path, token: str = SECRET) -> list[str]:
    needle = token.encode("utf-8")
    hits: list[str] = []
    for root, _dirs, files in os.walk(directory):
        for name in files:
            path = Path(root) / name
            if needle in path.read_bytes():
                hits.append(str(path.relative_to(directory)))
    return sorted(hits)


def _make_turn_and_atom() -> tuple[TurnRecord, FactAtom]:
    turn = TurnRecord(
        tenant_id="tenant-x",
        user_id="alice",
        session_id="s1",
        turn_index=0,
        turn_id="turn-0",
        speaker="Alice",
        content=f"My card ends in {SECRET}.",
        occurred_at=1_000.0,
        recorded_at=1_000.0,
    )
    atom = FactAtom(
        atom_id="a-secret",
        tenant_id="tenant-x",
        user_id="alice",
        session_id="s1",
        source_turn_id="turn-0",
        fact_text=f"My card ends in {SECRET}.",
        valid_at=1_000.0,
        recorded_at=1_000.0,
        last_accessed_at=1_000.0,
    )
    return turn, atom


# -- core engine: the API and the direct tables -----------------------------


def test_core_recall_after_delete_returns_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    try:
        assert db.recall("card", user_id="alice")["results"]
        db.delete_user("alice")
        assert db.recall("card", user_id="alice")["results"] == []
        assert db.recall("Berlin", user_id="alice")["results"] == []
        assert db.get_persona(user_id="alice") == {}
    finally:
        db.close()


def test_core_delete_leaves_the_other_user_intact(tmp_path):
    db = _seed_core(tmp_path)
    try:
        db.delete_user("alice")
        results = db.recall("Oslo", user_id="bob")["results"]
        assert any("Oslo" in item["fact"] for item in results)
        assert all(SECRET not in json.dumps(item) for item in results)
    finally:
        db.close()


def test_core_l0_logs_hold_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    db.delete_user("alice")
    db.close()
    assert not _table_rows_with_secret(tmp_path / "core.db")
    conn = sqlite3.connect(tmp_path / "core.db")
    try:
        assert conn.execute(
            "SELECT count(*) FROM l0_logs WHERE user_id = 'alice'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_core_l1_atoms_and_fts_hold_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    db.delete_user("alice")
    conn = db.conn
    assert conn.execute(
        "SELECT count(*) FROM l1_atoms WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM l1_atoms_fts WHERE l1_atoms_fts MATCH ?",
        (f'"{SECRET}"',),
    ).fetchone()[0] == 0
    db.close()


def test_core_l6_proof_chain_holds_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM l6_proof WHERE raw_snippet LIKE ?",
        (f"%{SECRET}%",),
    ).fetchone()[0] == 0
    db.close()


def test_core_persona_policy_episodes_hold_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    db.add_policy(f"never reveal {SECRET}", "secret", tenant_id="alice")
    db.delete_user("alice")
    conn = db.conn
    assert conn.execute(
        "SELECT count(*) FROM l3_persona WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM l2_episodes WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM l4_policies WHERE tenant_id = 'alice' OR rule LIKE ?",
        (f"%{SECRET}%",),
    ).fetchone()[0] == 0
    db.close()


def test_core_turn_windows_and_their_fts_hold_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    assert db.conn.execute(
        "SELECT count(*) FROM l1_turn_windows WHERE window_text LIKE ?",
        (f"%{SECRET}%",),
    ).fetchone()[0] >= 1
    db.delete_user("alice")
    conn = db.conn
    assert conn.execute(
        "SELECT count(*) FROM l1_turn_windows WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM l1_turn_windows_fts WHERE l1_turn_windows_fts MATCH ?",
        (f'"{SECRET}"',),
    ).fetchone()[0] == 0
    db.close()


def test_core_recall_feedback_holds_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    db.record_feedback(SECRET, _atom_with_secret(db), user_id="alice")
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM recall_feedback WHERE user_id = 'alice' OR query LIKE ?",
        (f"%{SECRET}%",),
    ).fetchone()[0] == 0
    db.close()


def test_core_procedure_steps_hold_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    db.add_procedure("card lost", [f"call the bank about {SECRET}"], user_id="alice")
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM l1_procedures WHERE user_id = 'alice' OR steps_json LIKE ?",
        (f"%{SECRET}%",),
    ).fetchone()[0] == 0
    db.close()


def test_core_entity_edges_hold_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    db.add(WORK_AT, user_id="alice", session_id="s1")
    assert db.conn.execute(
        "SELECT count(*) FROM l1_entity_edges WHERE user_id = 'alice' AND object LIKE ?",
        (f"%{SECRET}%",),
    ).fetchone()[0] == 1
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM l1_entity_edges WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    db.close()


def test_core_consolidation_rows_hold_no_deleted_user_data(tmp_path):
    db = _seed_core(tmp_path)
    db.consolidate("alice")
    atom = _atom_with_secret(db)
    db.delete_user("alice")
    conn = db.conn
    assert conn.execute(
        "SELECT count(*) FROM l1_consolidation WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM l1_consolidation_evidence WHERE source_atom_id = ?",
        (atom,),
    ).fetchone()[0] == 0
    db.close()


def test_core_outcome_log_holds_no_deleted_user_data(tmp_path):
    db = _seed_core(tmp_path)
    atom = _atom_with_secret(db)
    db.reinforce(atom, True)
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM l1_outcomes WHERE user_id = 'alice' OR atom_id = ?",
        (atom,),
    ).fetchone()[0] == 0
    db.close()


def test_core_clock_stamps_hold_no_deleted_user_data(tmp_path):
    db = _seed_core(tmp_path, writer_id="writer-1")
    assert db.conn.execute(
        "SELECT count(*) FROM l1_clocks WHERE user_id = 'alice'"
    ).fetchone()[0] >= 1
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM l1_clocks WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    db.close()


def test_core_write_counts_hold_no_deleted_user_data(tmp_path):
    db = _seed_core(tmp_path, auto_consolidate_every=1)
    assert db.conn.execute(
        "SELECT count(*) FROM l1_write_counts WHERE user_id = 'alice'"
    ).fetchone()[0] == 1
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM l1_write_counts WHERE user_id = 'alice'"
    ).fetchone()[0] == 0
    db.close()


def test_core_dense_vectors_hold_no_deleted_user_data(tmp_path):
    db = _seed_core(tmp_path)
    alice_window = db.conn.execute(
        "SELECT rowid FROM l1_turn_windows WHERE user_id = 'alice'"
    ).fetchone()[0]
    assert db.index_dense(lambda texts: [[0.1, 0.2] for _ in texts], "model-x") >= 1
    assert db.conn.execute(
        "SELECT count(*) FROM l2_vectors WHERE window_rowid = ?", (alice_window,)
    ).fetchone()[0] == 1
    db.delete_user("alice")
    assert db.conn.execute(
        "SELECT count(*) FROM l2_vectors WHERE window_rowid = ?", (alice_window,)
    ).fetchone()[0] == 0
    # Bob's vector stays; the delete must not clear another user's data.
    assert db.conn.execute("SELECT count(*) FROM l2_vectors").fetchone()[0] >= 1
    db.close()


# -- core engine: files, WAL and backups ------------------------------------


def test_core_closed_database_file_holds_no_plaintext(tmp_path):
    db = _seed_core(tmp_path)
    db.delete_user("alice")
    db.close()
    assert SECRET.encode() not in (tmp_path / "core.db").read_bytes()


def test_core_wal_copy_after_delete_holds_no_plaintext(tmp_path):
    db = _seed_core(tmp_path)
    db.delete_user("alice")
    crash = tmp_path / "crash"
    crash.mkdir()
    for suffix in ("", "-wal", "-shm"):
        source = Path(f"{tmp_path / 'core.db'}{suffix}")
        if source.exists():
            shutil.copy2(source, crash / source.name)
    db.close()
    assert _files_with_bytes(crash) == []


def test_core_backup_restore_does_not_resurrect(tmp_path):
    db = _seed_core(tmp_path)
    db.close()
    backup = tmp_path / "backup.db"
    shutil.copy2(tmp_path / "core.db", backup)

    db = InfinityDB(str(tmp_path / "core.db"))
    db.delete_user("alice")
    db.close()

    shutil.copy2(backup, tmp_path / "core.db")
    restored = InfinityDB(str(tmp_path / "core.db"))
    try:
        facts = [item["fact"] for item in restored.recall("card", user_id="alice")["results"]]
        assert not any(SECRET in fact for fact in facts)
    finally:
        restored.close()


def test_audit_receipt_and_export_hold_no_fact(tmp_path):
    db = _seed_core(tmp_path)
    try:
        receipt = audit.erase_with_receipt(db, "alice", confirm=True)
        assert audit.verify_receipt(receipt) is True
        assert SECRET not in json.dumps(receipt)
        after = audit.export_bundle(db, user_id="alice")
        assert SECRET not in json.dumps(after)
        assert after["count"] == 0
    finally:
        db.close()


# -- SqliteStorage backend --------------------------------------------------


def test_storage_delete_clears_tables_fts_and_closed_file(tmp_path):
    path = tmp_path / "store.db"
    storage = SqliteStorage(str(path))
    storage.initialize()
    turn, atom = _make_turn_and_atom()
    storage.append_turns([turn])
    storage.insert_atoms([atom])
    storage.upsert_persona_state("tenant-x", "alice", {"card": SECRET}, 1.0)
    storage.record_feedback("tenant-x", "alice", SECRET, "a-secret", 1.0, 2.0)
    assert storage.search_lexical("tenant-x", "alice", SECRET)
    storage.delete_user_data("tenant-x", "alice")
    assert storage.search_lexical("tenant-x", "alice", SECRET) == []
    storage.close()
    assert not _table_rows_with_secret(path)
    assert SECRET.encode() not in path.read_bytes()


def test_storage_wal_copy_after_delete_holds_no_plaintext(tmp_path):
    path = tmp_path / "store.db"
    storage = SqliteStorage(str(path))
    storage.initialize()
    turn, atom = _make_turn_and_atom()
    storage.append_turns([turn])
    storage.insert_atoms([atom])
    storage.delete_user_data("tenant-x", "alice")

    crash = tmp_path / "crash"
    crash.mkdir()
    for suffix in ("", "-wal", "-shm"):
        source = Path(f"{path}{suffix}")
        if source.exists():
            shutil.copy2(source, crash / source.name)
    storage.close()
    assert _files_with_bytes(crash) == []


# -- sealed vault and ledger ------------------------------------------------


def _vault(tmp_path: Path):
    pytest.importorskip("cryptography")
    from infinitydb.crypto import SovereignVault

    return SovereignVault(
        tmp_path / "sealed.db",
        keyring_path=tmp_path / "keys.db",
        ledger_path=tmp_path / "erasures.jsonl",
    )


def test_sealed_erasure_receipt_and_files_hold_no_plaintext(tmp_path):
    vault = _vault(tmp_path)
    vault.add(f"My card ends in {SECRET}.", "alice")
    vault.add("I live in Oslo.", "bob")
    receipt = vault.erase_with_ledger("alice", reason="adversarial-test")
    vault.reconcile_erasures()
    result = vault.recall("card", "alice")
    vault.close()

    assert result["masked"] >= 1
    assert all(item["fact"] == "[shredded]" for item in result["results"])
    assert SECRET not in json.dumps(receipt)
    assert _files_with_bytes(tmp_path) == []


def test_sealed_restore_with_reconcile_keeps_the_fact_erased(tmp_path):
    vault = _vault(tmp_path)
    vault.add(f"My card ends in {SECRET}.", "alice")
    backup_db = tmp_path / "sealed.pre.db"
    backup_keys = tmp_path / "keys.pre.db"
    shutil.copy2(tmp_path / "sealed.db", backup_db)
    shutil.copy2(tmp_path / "keys.db", backup_keys)
    receipt = vault.erase_with_ledger("alice")
    vault.close()

    shutil.copy2(backup_db, tmp_path / "sealed.db")
    shutil.copy2(backup_keys, tmp_path / "keys.db")
    restored = _vault(tmp_path)
    report = restored.reconcile_erasures()
    result = restored.recall("card", "alice")
    restored.close()

    assert report["re_shredded"] == 1
    assert result["masked"] >= 1
    assert all(item["fact"] == "[shredded]" for item in result["results"])
    from infinitydb.erasure import verify_receipt

    assert verify_receipt(receipt)["verified"] is True


def test_sealed_restored_old_keyring_without_reconcile_holds_no_fact(tmp_path):
    vault = _vault(tmp_path)
    vault.add(f"My card ends in {SECRET}.", "alice")
    backup_keys = tmp_path / "keys.pre.db"
    shutil.copy2(tmp_path / "keys.db", backup_keys)
    vault.erase_with_ledger("alice")
    vault.close()

    # The operator restores only the old keyring, and opens the vault without
    # calling reconcile_erasures(). recall() must re-apply the ledger itself.
    shutil.copy2(backup_keys, tmp_path / "keys.db")
    reopened = _vault(tmp_path)
    try:
        results = reopened.recall("card", "alice")["results"]
        assert all(not item["readable"] for item in results)
        assert all(SECRET not in item["fact"] for item in results)
    finally:
        reopened.close()


def test_sealed_receipt_ledger_and_keyring_hold_no_fact_or_key(tmp_path):
    vault = _vault(tmp_path)
    vault.add(f"My card ends in {SECRET}.", "alice")
    dek = vault.kms.dek("alice", create=False)
    assert dek is not None
    receipt = vault.erase_with_ledger("alice")
    ledger_text = (tmp_path / "erasures.jsonl").read_text(encoding="utf-8")
    receipt_text = json.dumps(receipt)
    vault.close()

    assert SECRET not in ledger_text
    assert SECRET not in receipt_text
    assert dek.hex() not in ledger_text
    assert dek.hex() not in receipt_text
    # The keyring row must be gone: nothing left can decrypt the sealed rows.
    conn = sqlite3.connect(tmp_path / "keys.db")
    try:
        assert conn.execute(
            "SELECT count(*) FROM entity_keys WHERE user_id = 'alice'"
        ).fetchone()[0] == 0
    finally:
        conn.close()
