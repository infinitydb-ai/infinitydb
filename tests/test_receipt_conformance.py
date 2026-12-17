"""Conformance: the erasure receipt is a contract with an auditor, not an internal dict.

`docs/RECEIPT-SPEC.md` is normative. This file pins it. A field rename in
`infinitydb/erasure.py` — `ledger_head` to `head`, `atoms_readable` to
`readable` — is the sort of change that looks harmless in a diff and quietly
breaks every downstream verifier, so it fails here under a name that says why.

Standard library only: no ``cryptography``, no keyring file, no database. The
point of the format is that it verifies on a machine that cannot decrypt
anything, and a conformance test that needs the crypto extra would not run where
that matters.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from infinitydb.erasure import (
    RECEIPT_VERSION,
    ErasureAttestor,
    ErasureLedger,
    verify_receipt,
)

#: docs/RECEIPT-SPEC.md §3.1 — every field, no more and no fewer.
RECEIPT_FIELDS = {
    "receipt_version",
    "issued_at",
    "tenant_id",
    "user_id",
    "key_fingerprint",
    "revoked_at",
    "ledger_seq",
    "ledger_head",
    "ledger_anchor",
    "key_existed",
    "key_present_now",
    "atoms",
    "atoms_readable",
    "entries",
    "digest",
}

#: docs/RECEIPT-SPEC.md §3.2.
ENTRY_FIELDS = {
    "seq",
    "prev",
    "ts",
    "tenant_id",
    "user_id",
    "key_fingerprint",
    "reason",
    "entry_hash",
}


class _Keyring:
    """The three KMS methods the attestor needs, with no crypto involved."""

    def __init__(self) -> None:
        self.keys: dict[tuple[str, str], bytes] = {}

    def dek(self, user_id, tenant_id="default", create=False):
        slot = (tenant_id, user_id)
        if slot not in self.keys:
            if not create:
                return None
            self.keys[slot] = hashlib.sha256(f"dek:{tenant_id}:{user_id}".encode()).digest()
        return self.keys[slot]

    def has_key(self, user_id, tenant_id="default") -> bool:
        return (tenant_id, user_id) in self.keys

    def shred_entity(self, user_id, tenant_id="default") -> bool:
        return self.keys.pop((tenant_id, user_id), None) is not None


def _canonical(payload) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _resign(receipt):
    """What a forger does: change the body, recompute the digest."""
    body = {key: value for key, value in receipt.items() if key != "digest"}
    body["digest"] = hashlib.sha256(_canonical(body)).hexdigest()
    return body


def _receipt(tmp_path, user_id="alice"):
    kms = _Keyring()
    kms.dek(user_id, create=True)
    ledger = ErasureLedger(tmp_path / "erasures.jsonl")
    return ErasureAttestor(kms, ledger).erase(user_id)


def test_version_string_matches_the_spec():
    assert RECEIPT_VERSION == "oams-erasure-receipt/1.0"


def test_receipt_field_set_is_exactly_the_specified_one(tmp_path):
    receipt = _receipt(tmp_path)
    assert set(receipt) == RECEIPT_FIELDS, (
        "docs/RECEIPT-SPEC.md §3.1 and infinitydb/erasure.py have diverged: "
        f"unexpected {sorted(set(receipt) - RECEIPT_FIELDS)}, "
        f"missing {sorted(RECEIPT_FIELDS - set(receipt))}"
    )


def test_entry_field_set_is_exactly_the_specified_one(tmp_path):
    receipt = _receipt(tmp_path)
    for entry in receipt["entries"]:
        assert set(entry) == ENTRY_FIELDS, (
            "docs/RECEIPT-SPEC.md §3.2 and the ledger entry have diverged: "
            f"unexpected {sorted(set(entry) - ENTRY_FIELDS)}, "
            f"missing {sorted(ENTRY_FIELDS - set(entry))}"
        )


def test_digest_is_sha256_over_canonical_json_of_every_other_field(tmp_path):
    receipt = _receipt(tmp_path)
    body = {key: value for key, value in receipt.items() if key != "digest"}
    assert receipt["digest"] == hashlib.sha256(_canonical(body)).hexdigest()
    # The encoding is part of the contract: sorted keys, no spaces.
    assert b" " not in _canonical(body)


def test_a_fresh_receipt_verifies_and_survives_a_json_round_trip(tmp_path):
    receipt = _receipt(tmp_path)
    result = verify_receipt(receipt)
    assert result == {"verified": True, "reason": "", "entries": 1}

    reparsed = json.loads(json.dumps(receipt))
    assert reparsed == receipt
    assert verify_receipt(reparsed)["verified"] is True


def test_a_renamed_field_is_refused(tmp_path):
    """`ledger_head` becomes `head`. The digest is valid; the receipt is not."""
    receipt = _receipt(tmp_path)
    renamed = dict(receipt)
    renamed["head"] = renamed.pop("ledger_head")
    result = verify_receipt(_resign(renamed))
    assert result["verified"] is False
    assert result["reason"]


def test_a_dropped_required_field_is_refused_by_name(tmp_path):
    receipt = _receipt(tmp_path)
    dropped = {key: value for key, value in receipt.items() if key != "ledger_anchor"}
    result = verify_receipt(_resign(dropped))
    assert result["verified"] is False
    assert "ledger_anchor" in result["reason"]


def test_an_unknown_version_is_refused_even_with_a_valid_digest(tmp_path):
    receipt = _receipt(tmp_path)
    upgraded = dict(receipt)
    upgraded["receipt_version"] = "oams-erasure-receipt/2.0"
    result = verify_receipt(_resign(upgraded))
    assert result["verified"] is False
    assert "2.0" in result["reason"] or "version" in result["reason"]


def test_an_edited_entry_is_refused_even_when_the_receipt_is_resigned(tmp_path):
    receipt = _receipt(tmp_path)
    forged = json.loads(json.dumps(receipt))
    forged["entries"][-1]["reason"] = "convenience"
    assert verify_receipt(_resign(forged))["verified"] is False


def test_a_receipt_with_no_ledger_entries_is_refused(tmp_path):
    receipt = _receipt(tmp_path)
    empty = dict(receipt)
    empty["entries"] = []
    result = verify_receipt(_resign(empty))
    assert result["verified"] is False
    assert "entries" in result["reason"]


def test_an_anchor_from_before_the_erasure_is_refused(tmp_path):
    """The one check that survives a party who rewrites the ledger."""
    receipt = _receipt(tmp_path)
    stale = {"count": 5, "head": "0" * 64}
    result = verify_receipt(receipt, anchor=stale)
    assert result["verified"] is False
    assert "anchor" in result["reason"] or "rewritten" in result["reason"]
