"""The pack is a deliverable, so it has to survive being checked by a stranger.

Two properties matter: a pack that verifies is byte-identical to what was issued,
and a pack that has been touched fails with a reason that names the file.
"""
from __future__ import annotations

import json

import pytest

pytest.importorskip("cryptography")

from infinitydb.attestation import (
    ANCHOR,
    MANIFEST,
    PACK_FORMAT,
    RECEIPT,
    REPORT,
    build_pack,
    verify_pack,
)
from infinitydb.crypto import SovereignVault


@pytest.fixture()
def pack(tmp_path):
    db = tmp_path / "sealed.db"
    keys = tmp_path / "keys.db"
    ledger = tmp_path / "erasures.jsonl"
    vault = SovereignVault(db, keyring_path=keys)
    vault.add("I live in Berlin.", "alice")
    vault.add("My card ends in 4471.", "alice")
    vault.add("I live in Oslo.", "bob")
    vault.close()

    out = tmp_path / "attestation"
    result = build_pack(
        db_path=db,
        keys_path=keys,
        ledger_path=ledger,
        subject="alice",
        out_dir=out,
        client="Acme Bank",
        reason="dsar-2026-12",
        prepared_by="A. Person",
    )
    return out, result


def test_pack_verifies_and_names_its_files(pack):
    out, result = pack
    assert result["offline"]["verified"] is True
    checked = verify_pack(out)
    assert checked["ok"] is True, checked["reason"]
    assert set(checked["files"]) == {ANCHOR, RECEIPT, REPORT, "transcript.txt"}

    manifest = json.loads((out / MANIFEST).read_text(encoding="utf-8"))
    assert manifest["pack_format"] == PACK_FORMAT
    assert manifest["subject"] == "alice"


def test_report_states_the_four_things_it_did_not_observe(pack):
    out, _ = pack
    report = (out / REPORT).read_text(encoding="utf-8")
    assert "Your backups were not tested." in report
    assert "not a permanent ban" in report
    assert "cannot detect its own rollback" in report
    assert "not a legal opinion and not a certification" in report
    assert "atoms_readable" not in report  # the prose uses the observed values
    assert "| Atoms readable after erasure | 0 |" in report


def test_a_modified_file_fails_and_is_named(pack):
    out, _ = pack
    report = out / REPORT
    report.write_text(report.read_text(encoding="utf-8") + "\nedited\n", encoding="utf-8")
    checked = verify_pack(out)
    assert checked["ok"] is False
    assert f"{REPORT} was modified" in checked["reason"]


def test_a_modified_receipt_fails_even_if_the_manifest_is_rebuilt(pack):
    """The manifest is not the only defence: the receipt verifies itself."""
    out, _ = pack
    receipt = json.loads((out / RECEIPT).read_text(encoding="utf-8"))
    receipt["revoked_at"] = receipt["revoked_at"] - 86_400
    (out / RECEIPT).write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")

    from infinitydb.attestation import _sha256_file

    manifest = json.loads((out / MANIFEST).read_text(encoding="utf-8"))
    manifest["files"][RECEIPT] = _sha256_file(out / RECEIPT)
    (out / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")

    checked = verify_pack(out)
    assert checked["ok"] is False
    assert "receipt did not verify" in checked["reason"]
