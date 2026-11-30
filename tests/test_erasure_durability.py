"""Tier 0 item 1: erasure that survives a backup restore.

The property under test is the one a security reviewer asks about second:
a shredded entity must stay shredded after the operator restores yesterday's
backup over the live files. ``SovereignVault.shred_entity`` alone does not
deliver it — the first test here demonstrates that, so the fix has something
to fail against.
"""
from __future__ import annotations

import hashlib
import json
import shutil

import pytest

pytest.importorskip("cryptography")

from infinitydb.crypto import SovereignVault
from infinitydb.erasure import (
    ErasureAttestor,
    ErasureLedger,
    key_fingerprint,
    verify_receipt,
)


def _digest(payload):
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _vault(tmp_path, name="sealed.db"):
    return SovereignVault(tmp_path / name, keyring_path=tmp_path / "keys.db")


def _snapshot(tmp_path, tag):
    db = tmp_path / f"sealed.{tag}.bak"
    keys = tmp_path / f"keys.{tag}.bak"
    shutil.copy2(tmp_path / "sealed.db", db)
    shutil.copy2(tmp_path / "keys.db", keys)
    return db, keys


def test_restore_from_backup_resurrects_a_plain_shred(tmp_path):
    """The vulnerability, stated as a test.

    Without a ledger the deletion lives only in the keyring file; restoring
    yesterday's keyring brings the key back and the entity is readable again.
    This test exists to keep the gap honest, not to bless it.
    """
    vault = _vault(tmp_path)
    vault.add("I live in Berlin.", "alice")
    db, keys = _snapshot(tmp_path, "plain")

    assert vault.shred_entity("alice") is True
    assert vault.recall("berlin", "alice")["masked"] == 1
    vault.close()

    shutil.copy2(db, tmp_path / "sealed.db")
    shutil.copy2(keys, tmp_path / "keys.db")
    restored = _vault(tmp_path)
    assert restored.recall("berlin", "alice")["masked"] == 0
    assert restored.recall("berlin", "alice")["results"][0]["readable"] is True
    restored.close()


def test_reconcile_makes_erasure_survive_the_restore(tmp_path):
    vault = _vault(tmp_path)
    vault.add("I live in Berlin.", "alice")
    vault.add("I live in Oslo.", "bob")
    alice_atom = vault.recall("berlin", "alice")["results"][0]["id"]
    ledger_path = tmp_path / "erasures.jsonl"
    db, keys = _snapshot(tmp_path, "pre")

    attestor = ErasureAttestor.from_vault(vault, ledger_path)
    receipt = attestor.erase("alice")
    assert receipt["atoms"] == 1
    assert receipt["atoms_readable"] == 0
    assert receipt["key_present_now"] is False
    assert vault.recall("berlin", "alice")["masked"] == 1
    vault.close()

    # The operator restores the backup taken before the erasure.
    shutil.copy2(db, tmp_path / "sealed.db")
    shutil.copy2(keys, tmp_path / "keys.db")
    restored = _vault(tmp_path)
    assert restored.recall("berlin", "alice")["masked"] == 0  # resurrected

    report = ErasureAttestor.from_vault(restored, ledger_path).reconcile()
    assert report["revoked_entities"] == 1
    assert report["re_shredded"] == 1

    assert restored.recall("berlin", "alice")["masked"] == 1
    assert restored.recall("berlin", "alice")["results"][0]["fact"] == "[shredded]"
    # Bob's key is untouched, and a shred still never invalidates history.
    assert restored.recall("oslo", "bob")["results"][0]["readable"] is True
    assert restored.verify_proof(alice_atom)["verified"] is True

    again = ErasureAttestor.from_vault(restored, ledger_path).reconcile()
    assert again["re_shredded"] == 0
    assert again["already_absent"] == 1
    restored.close()


def test_receipt_verifies_offline_without_keys(tmp_path):
    vault = _vault(tmp_path)
    vault.add("I prefer dark mode.", "alice")
    receipt = ErasureAttestor.from_vault(vault, tmp_path / "erasures.jsonl").erase(
        "alice"
    )
    vault.close()

    # A verifier with no keyring, no database, and no cryptography extra.
    assert verify_receipt(receipt)["verified"] is True
    assert verify_receipt(json.loads(json.dumps(receipt)))["verified"] is True
    assert receipt["key_fingerprint"] == receipt["entries"][-1]["key_fingerprint"]


def test_receipt_rejects_a_tampered_body(tmp_path):
    vault = _vault(tmp_path)
    vault.add("I live in Berlin.", "alice")
    receipt = ErasureAttestor.from_vault(vault, tmp_path / "erasures.jsonl").erase(
        "alice"
    )
    vault.close()

    forged = dict(receipt)
    forged["revoked_at"] = receipt["revoked_at"] - 86_400
    assert verify_receipt(forged)["verified"] is False

    # A forger who recomputes the digest is still caught: the entry hash is
    # over the entry's own content, and that is checked independently.
    forged_entry = json.loads(json.dumps(receipt))
    forged_entry["entries"][-1]["reason"] = "convenience"
    forged_entry.pop("digest")
    forged_entry["digest"] = _digest(forged_entry)
    assert verify_receipt(forged_entry)["verified"] is False


def test_receipt_fails_while_the_key_still_exists(tmp_path):
    vault = _vault(tmp_path)
    vault.add("I live in Berlin.", "alice")
    attestor = ErasureAttestor.from_vault(vault, tmp_path / "erasures.jsonl")
    receipt = attestor.erase("alice")
    # Re-create the key the way a write after erasure would, then re-issue.
    vault.kms.dek("alice", create=True)
    stale = attestor.receipt("alice")
    assert stale["key_present_now"] is True
    assert verify_receipt(stale)["verified"] is False
    assert verify_receipt(receipt)["verified"] is True
    vault.close()


def test_ledger_detects_edits_and_truncation(tmp_path):
    ledger = ErasureLedger(tmp_path / "erasures.jsonl")
    ledger.append(tenant_id="default", user_id="alice", key_fingerprint="a" * 16)
    ledger.append(tenant_id="default", user_id="bob", key_fingerprint="b" * 16)
    assert ledger.verify()["ok"] is True
    anchor = ledger.anchor()
    assert anchor["count"] == 2

    edited = tmp_path / "edited.jsonl"
    edited.write_text(
        (tmp_path / "erasures.jsonl").read_text().replace('"bob"', '"eve"'),
        encoding="utf-8",
    )
    assert ErasureLedger(edited).verify()["ok"] is False

    truncated = tmp_path / "truncated.jsonl"
    truncated.write_text(
        (tmp_path / "erasures.jsonl").read_text().splitlines()[0] + "\n",
        encoding="utf-8",
    )
    result = ErasureLedger(truncated).verify(anchor=anchor)
    assert result["ok"] is False
    assert "rolled back" in result["reason"]
    # The documented limit, asserted: a ledger is self-consistent after its own
    # tail is cut, so only an anchor published elsewhere catches the rollback.
    assert ErasureLedger(truncated).verify()["ok"] is True
    assert len(ErasureLedger(truncated).entries()) == 1


def test_erase_records_fingerprint_before_destroying_the_key(tmp_path):
    vault = _vault(tmp_path)
    vault.add("I live in Berlin.", "alice")
    dek = vault.kms.dek("alice", create=False)
    expected = key_fingerprint(dek)

    receipt = ErasureAttestor.from_vault(vault, tmp_path / "erasures.jsonl").erase(
        "alice"
    )
    assert receipt["key_fingerprint"] == expected
    assert vault.kms.has_key("alice") is False
    vault.close()


def test_erase_of_an_unknown_entity_is_still_recorded(tmp_path):
    vault = _vault(tmp_path)
    attestor = ErasureAttestor.from_vault(vault, tmp_path / "erasures.jsonl")
    receipt = attestor.erase("nobody")
    assert receipt["key_existed"] is False
    assert receipt["key_fingerprint"] is None
    assert attestor.is_revoked("nobody") is True
    assert receipt["atoms"] == 0
    vault.close()
