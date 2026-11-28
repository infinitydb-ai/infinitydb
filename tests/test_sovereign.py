"""Step 2: optional sovereignty — per-entity keys, shredding, signatures, ACLs.

Skipped cleanly when the ``crypto`` extra is not installed; the import-without-
the-extra contract is tested separately and needs no dependency.
"""
from __future__ import annotations

import json
import os

import pytest

from infinitydb import InfinityDB

pytest.importorskip("cryptography")

from infinitydb.crypto import AgentProvenanceSigner, PerEntityKMS, SovereignVault, SwarmACL


def test_aes_gcm_round_trip_and_ciphertext_only_on_disk(tmp_path):
    vault = SovereignVault(
        tmp_path / "sealed.db", keyring_path=tmp_path / "keys.db"
    )
    vault.add("I prefer dark mode. I live in Berlin.", "alice")

    result = vault.recall("berlin", "alice")
    assert result["masked"] == 0
    assert result["results"][0]["fact"] == "I live in Berlin"
    assert result["results"][0]["readable"] is True

    raw = (tmp_path / "sealed.db").read_bytes()
    assert b"Berlin" not in raw
    assert b"I prefer dark mode" not in raw
    # The key never lands in the memory file, and the keyring is 0600.
    assert b"Berlin" not in (tmp_path / "keys.db").read_bytes()
    assert oct(os.stat(tmp_path / "keys.db").st_mode & 0o777) == oct(0o600)

    token = vault.conn.execute("SELECT ciphertext FROM sealed_atoms LIMIT 1").fetchone()[0]
    assert PerEntityKMS.is_encrypted(token)
    assert token.count(":") >= 3


def test_shred_entity_masks_reads_and_keeps_proofs_verifiable(tmp_path):
    vault = SovereignVault(
        tmp_path / "sealed.db", keyring_path=tmp_path / "keys.db"
    )
    vault.add("I live in Berlin.", "alice")
    vault.add("I live in Oslo.", "bob")
    atom = vault.recall("berlin", "alice")["results"][0]
    assert vault.verify_proof(atom["id"])["verified"] is True

    assert vault.shred_entity("alice") is True
    assert vault.shred_entity("alice") is False  # already gone, O(1) idempotent

    masked = vault.recall("berlin", "alice")
    assert masked["masked"] == 1
    assert masked["results"][0]["fact"] == "[shredded]"
    assert masked["results"][0]["readable"] is False
    # A shred removes readability, not history: the chain still verifies.
    assert vault.verify_proof(atom["id"])["verified"] is True
    # Another entity is untouched.
    assert vault.recall("oslo", "bob")["results"][0]["fact"] == "I live in Oslo"

    # as_of over shredded data masks instead of raising.
    history = vault.as_of("berlin", "alice", ts=atom["ts"] + 1)
    assert history["results"][0]["fact"] == "[shredded]"


def test_per_entity_keys_are_distinct_and_scoped(tmp_path):
    kms = PerEntityKMS(tmp_path / "keys.db")
    alice = kms.dek("alice")
    bob = kms.dek("bob")
    assert alice != bob and len(alice) == 32
    token = kms.encrypt("secret", "alice")
    assert kms.decrypt(token, "alice") == "secret"
    # A token copied into another entity's row does not decrypt under its key.
    assert kms.decrypt(token, "bob") is None
    assert kms.decrypt("not-a-token", "alice") is None


def test_ed25519_provenance_accepts_valid_and_rejects_tampered(tmp_path):
    kms = PerEntityKMS(tmp_path / "keys.db")
    signer = AgentProvenanceSigner(kms)
    public = signer.register_agent("agent-7")
    assert public == signer.register_agent("agent-7")  # stable, not regenerated

    args = ("alice", "user", "lives_in", "Berlin", 1_700_000_000.0)
    signature = signer.sign(*args, "agent-7")
    assert signer.verify(signature, *args, "agent-7") is True

    tampered = ("alice", "user", "lives_in", "Lisbon", 1_700_000_000.0)
    assert signer.verify(signature, *tampered, "agent-7") is False
    assert signer.verify(signature, *args, "unknown-agent") is False
    assert signer.verify("", *args, "agent-7") is False

    vault = SovereignVault(
        tmp_path / "sealed.db",
        keyring_path=tmp_path / "keys.db",
        require_signed_writes=True,
    )
    with pytest.raises(PermissionError, match="signed writes"):
        vault.add("I live in Berlin.", "alice")
    with pytest.raises(PermissionError, match="signature verification"):
        vault.add("I live in Berlin.", "alice", agent_id="agent-7", signature="bogus")
    good = vault.signer.sign(
        "alice", "", "", "", 1_700_000_001.0, "agent-7"
    )
    log_id = vault.add(
        "I live in Berlin.",
        "alice",
        ts=1_700_000_001.0,
        agent_id="agent-7",
        signature=good,
    )
    assert log_id.startswith("L0_")


def test_swarm_acl_read_and_write_filtering_is_enforced_by_the_engine():
    acl = SwarmACL(
        {
            "admin": {"read": ["*"], "write": ["*"]},
            "writer": {"read": ["*"], "write": ["preference"]},
            "guest": {"read": ["preference"], "write": []},
        }
    )
    db = InfinityDB()

    db.add("I live in Berlin.", user_id="acl-user", acl=acl, agent_roles=["writer"])
    assert db.denied_writes == 1
    assert [row["category"] for row in db.conn.execute("SELECT category FROM l1_atoms")] == []

    db.add("I prefer dark mode.", user_id="acl-user", acl=acl, agent_roles=["writer"])
    assert db.denied_writes == 1
    assert [row["category"] for row in db.conn.execute("SELECT category FROM l1_atoms")] == [
        "preference"
    ]

    db.add("I live in Berlin.", user_id="acl-admin", acl=acl, agent_roles=["admin"])
    assert db.recall("Berlin", user_id="acl-admin", n=3, acl=acl,
                     agent_roles=["guest"])["results"] == []
    as_admin = db.recall("Berlin", user_id="acl-admin", n=3, acl=acl,
                         agent_roles=["admin"])["results"]
    assert as_admin and as_admin[0]["category"] == "location"

    # Without acl/roles the engine behaves exactly as before.
    assert db.recall("Berlin", user_id="acl-admin", n=3)["results"]

    with pytest.raises(TypeError, match="acl_read"):
        db.recall("Berlin", user_id="acl-admin", acl=object(), agent_roles=["admin"])


def test_acl_defaults_deny_unknown_roles_and_are_describable():
    acl = SwarmACL()
    assert acl.acl_read(["nobody"], "fact") is False
    assert acl.acl_write(["reader"], "fact") is False
    assert acl.acl_read(["reader"], "identity") is True
    assert acl.acl_read(["guest"], "identity") is False
    assert acl.acl_write(["writer"], "identity") is False
    assert acl.acl_write(["admin"], "identity") is True
    described = acl.describe()
    assert described["admin"]["write"] == ["*"]
    assert "guest" in described
    json.dumps(described)  # serialisable for a config dump


def test_importing_without_cryptography_is_clean_and_actionable(monkeypatch):
    import infinitydb  # noqa: F401 - must import with no extra installed
    import infinitydb.crypto.sovereign as sovereign

    monkeypatch.setattr(sovereign, "_HAVE_CRYPTO", False)
    with pytest.raises(ImportError, match=r'pip install "infinitydb-ai\[crypto\]"'):
        sovereign.SovereignVault(":memory:")
    with pytest.raises(ImportError, match=r'pip install "infinitydb-ai\[crypto\]"'):
        sovereign.PerEntityKMS(":memory:")
