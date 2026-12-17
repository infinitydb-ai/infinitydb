"""Durable erasure: a shred that survives a backup restore.

Tier 0 item 1 of the ten-year build order. The gap it closes:

    :meth:`SovereignVault.shred_entity` deletes the DEK, which makes the
    ciphertext unreadable — in that process, on that filesystem. Restore a
    backup taken before the shred and the key returns with the data, so the
    entity is readable again. "What about backups?" is the second question in
    every security review, and until now the honest answer was "we hope not".

The fix is write-ahead revocation. A revocation is appended to an append-only,
hash-chained ledger *before* the DEK is deleted. On every open after a restore,
:meth:`ErasureAttestor.reconcile` replays the ledger against the keyring: any key
the ledger says was revoked is deleted again, so a restored snapshot cannot
resurrect an erased entity. The ledger is a plain file, so it ships to the same
place the backups go, and it is verifiable offline by anyone holding a receipt —
no key, no database, no trust in the vendor.

Limit, stated because every claim in this project states its limit: the ledger
cannot detect its **own** wholesale rollback. Restore an old ledger next to an
old backup and the revocation is gone. That is what :meth:`ErasureLedger.anchor`
is for: publish the head hash somewhere the restore cannot reach — a ticket, a
log, an email to the DPO — and :meth:`ErasureLedger.verify` catches the
truncation. A ledger cannot protect itself from the party who can delete it.

Second limit: revocation is durable against restore, and it is not a permanent
ban on the same entity id writing again. A new write creates a new DEK, which is
correct for a new session and wrong for a DSAR closure; callers that must refuse
the second case check :meth:`ErasureAttestor.is_revoked` before writing.

Standard library only. Nothing here imports ``cryptography``: the ledger and the
receipt work on fingerprints and hashes, so they verify on a machine that cannot
decrypt anything.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any

RECEIPT_VERSION = "oams-erasure-receipt/1.0"

# The field sets are normative: docs/RECEIPT-SPEC.md, pinned by
# tests/test_receipt_conformance.py. Renaming one here without a new
# RECEIPT_VERSION breaks every verifier that was written against the spec.
_ENTRY_KEYS = ("seq", "prev", "ts", "tenant_id", "user_id", "key_fingerprint", "reason")
_RECEIPT_KEYS = (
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
)


class ErasureLedgerError(RuntimeError):
    """The ledger is corrupt, truncated, or was rolled back."""


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def key_fingerprint(dek: bytes | None) -> str | None:
    """A short, non-reversible identifier for a DEK.

    Recorded *before* the key is destroyed, so a receipt can name the key that
    was erased without ever storing it. Sixteen hex characters of SHA-256 is
    plenty to distinguish two keys and useless for recovering either.
    """
    if dek is None:
        return None
    return _sha256(bytes(dek))[:16]


class ErasureLedger:
    """Append-only, hash-chained record of erased entities.

    One JSON object per line. Each entry hashes its predecessor, so editing any
    historical line breaks the chain from that point on. ``fsync`` on every
    append: a revocation the process acknowledged has reached the disk before
    the DEK is deleted.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = os.path.abspath(os.fspath(path))
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    # -- reading -----------------------------------------------------------
    def _load(self) -> list[dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        entries: list[dict[str, Any]] = []
        with open(self.path, "r", encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise ErasureLedgerError(
                        f"{self.path}: line {lineno} is not JSON"
                    ) from exc
        return entries

    def entries(self) -> list[dict[str, Any]]:
        """Every entry, after verifying the chain."""
        result = self.verify()
        if not result["ok"]:
            raise ErasureLedgerError(result["reason"])
        return self._load()

    def verify(self, anchor: dict[str, Any] | None = None) -> dict[str, Any]:
        """Recompute the chain, optionally against a previously published anchor."""
        try:
            entries = self._load()
        except ErasureLedgerError as exc:
            return {"ok": False, "entries": 0, "head": "", "reason": str(exc)}

        prev = ""
        for index, entry in enumerate(entries, 1):
            if entry.get("seq") != index:
                return {
                    "ok": False,
                    "entries": len(entries),
                    "head": prev,
                    "reason": f"entry {index} has seq {entry.get('seq')!r}",
                }
            if entry.get("prev") != prev:
                return {
                    "ok": False,
                    "entries": len(entries),
                    "head": prev,
                    "reason": f"entry {index} does not link to its predecessor",
                }
            body = {key: value for key, value in entry.items() if key != "entry_hash"}
            if _sha256(_canonical(body)) != entry.get("entry_hash"):
                return {
                    "ok": False,
                    "entries": len(entries),
                    "head": prev,
                    "reason": f"entry {index} has been modified",
                }
            prev = entry["entry_hash"]

        if anchor:
            wanted = int(anchor.get("count", 0))
            head = str(anchor.get("head", ""))
            if wanted > len(entries):
                return {
                    "ok": False,
                    "entries": len(entries),
                    "head": prev,
                    "reason": (
                        f"ledger rolled back: anchor holds {wanted} entries, "
                        f"this file has {len(entries)}"
                    ),
                }
            if wanted and entries[wanted - 1]["entry_hash"] != head:
                return {
                    "ok": False,
                    "entries": len(entries),
                    "head": prev,
                    "reason": "ledger rewritten: entry at the anchored index differs",
                }

        return {"ok": True, "entries": len(entries), "head": prev, "reason": ""}

    def revoked(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Latest revocation per ``(tenant_id, user_id)``."""
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in self.entries():
            latest[(entry["tenant_id"], entry["user_id"])] = entry
        return latest

    def anchor(self) -> dict[str, Any]:
        """A head to publish elsewhere. See the module limit note."""
        entries = self.entries()
        return {
            "count": len(entries),
            "head": entries[-1]["entry_hash"] if entries else "",
        }

    def head(self) -> dict[str, Any]:
        entries = self.entries()
        return {
            "count": len(entries),
            "head": entries[-1]["entry_hash"] if entries else "",
        }

    # -- writing -----------------------------------------------------------
    def append(
        self,
        *,
        tenant_id: str,
        user_id: str,
        key_fingerprint: str | None,
        reason: str = "dsar",
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Append one revocation and fsync it. Returns the stored entry."""
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        existing = self._load()
        body = {
            "seq": len(existing) + 1,
            "prev": existing[-1]["entry_hash"] if existing else "",
            "ts": float(ts) if ts is not None else time.time(),
            "tenant_id": tenant_id,
            "user_id": user_id,
            "key_fingerprint": key_fingerprint,
            "reason": str(reason),
        }
        entry = dict(body)
        entry["entry_hash"] = _sha256(_canonical(body))
        line = _canonical(entry) + b"\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        return entry


class ErasureAttestor:
    """Binds a keyring to a ledger: erase, reconcile after a restore, receipt.

    ``vault`` is optional and only used to report how many atoms became
    unreadable. The ledger and receipts work without it, and without the
    ``crypto`` extra, because they never touch key material.
    """

    def __init__(self, kms: Any, ledger: ErasureLedger, *, vault: Any = None) -> None:
        self.kms = kms
        self.ledger = ledger
        self.vault = vault

    @classmethod
    def from_vault(
        cls, vault: Any, ledger_path: str | os.PathLike[str]
    ) -> ErasureAttestor:
        return cls(vault.kms, ErasureLedger(ledger_path), vault=vault)

    # -- state -------------------------------------------------------------
    def is_revoked(self, user_id: str, tenant_id: str = "default") -> bool:
        return (tenant_id, user_id) in self.ledger.revoked()

    # -- erasure -----------------------------------------------------------
    def erase(
        self,
        user_id: str,
        tenant_id: str = "default",
        *,
        reason: str = "dsar",
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Write-ahead revocation, then key destruction.

        The ledger entry is durable before the key is touched. If the process
        dies between the two, the ledger says revoked and :meth:`reconcile`
        finishes the job on the next open — the safe direction of failure.
        """
        dek = self.kms.dek(user_id, tenant_id, create=False)
        fingerprint = key_fingerprint(dek)
        entry = self.ledger.append(
            tenant_id=tenant_id,
            user_id=user_id,
            key_fingerprint=fingerprint,
            reason=reason,
            ts=ts,
        )
        existed = bool(self.kms.shred_entity(user_id, tenant_id))
        return self.receipt(user_id, tenant_id, entry=entry, key_existed=existed)

    def reconcile(self) -> dict[str, Any]:
        """Re-apply every revocation to the keyring. Run this on every open.

        After a restore this is what turns "the backup brought the key back"
        into "the backup brought a key back and we deleted it again". It is
        idempotent and cheap: one lookup per revoked entity.
        """
        revoked = self.ledger.revoked()
        re_shredded = 0
        already_absent = 0
        for tenant_id, user_id in revoked:
            if self.kms.has_key(user_id, tenant_id):
                self.kms.shred_entity(user_id, tenant_id)
                re_shredded += 1
            else:
                already_absent += 1
        return {
            "revoked_entities": len(revoked),
            "re_shredded": re_shredded,
            "already_absent": already_absent,
            "ledger": self.ledger.head(),
        }

    # -- receipts ----------------------------------------------------------
    def receipt(
        self,
        user_id: str,
        tenant_id: str = "default",
        *,
        entry: dict[str, Any] | None = None,
        key_existed: bool | None = None,
    ) -> dict[str, Any]:
        """A document a DPO, an auditor, or a customer's counsel can verify offline."""
        entries = [
            item
            for item in self.ledger.entries()
            if item["tenant_id"] == tenant_id and item["user_id"] == user_id
        ]
        if not entries:
            raise KeyError(f"no erasure recorded for ({tenant_id}, {user_id})")
        latest = entry or entries[-1]
        probe = self._probe(tenant_id, user_id)
        payload: dict[str, Any] = {
            "receipt_version": RECEIPT_VERSION,
            "issued_at": time.time(),
            "tenant_id": tenant_id,
            "user_id": user_id,
            "key_fingerprint": latest["key_fingerprint"],
            "revoked_at": latest["ts"],
            "ledger_seq": latest["seq"],
            "ledger_head": latest["entry_hash"],
            "ledger_anchor": self.ledger.anchor(),
            "key_existed": key_existed,
            "key_present_now": bool(self.kms.has_key(user_id, tenant_id)),
            "atoms": probe["atoms"] if probe else None,
            "atoms_readable": probe["readable"] if probe else None,
            "entries": entries,
        }
        payload["digest"] = _sha256(_canonical(payload))
        return payload

    def _probe(self, tenant_id: str, user_id: str) -> dict[str, int] | None:
        if self.vault is None:
            return None
        rows = self.vault.conn.execute(
            "SELECT ciphertext FROM sealed_atoms WHERE tenant_id = ? AND user_id = ?",
            (tenant_id, user_id),
        ).fetchall()
        readable = sum(
            1
            for row in rows
            if self.kms.decrypt(row[0], user_id, tenant_id) is not None
        )
        return {"atoms": len(rows), "readable": readable}


def verify_receipt(
    receipt: dict[str, Any], anchor: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Check a receipt with no key, no database, and no vendor.

    Implements ``docs/RECEIPT-SPEC.md`` §5 in order: version, completeness,
    digest, entries, entity binding, sequence, entry hashes, head, key gone,
    atoms unreadable, then the optional anchor.

    ``anchor`` is the head you published when the erasure happened. Passing it
    is what makes the check meaningful against a party who could rewrite the
    ledger; without it the receipt is self-consistent and the caller is trusting
    whoever produced it.
    """
    version = receipt.get("receipt_version")
    if version != RECEIPT_VERSION:
        return {
            "verified": False,
            "reason": f"unknown receipt version {version!r}; expected {RECEIPT_VERSION}",
        }
    missing = [field for field in _RECEIPT_KEYS if field not in receipt]
    if missing:
        return {"verified": False, "reason": f"receipt is missing {', '.join(missing)}"}

    body = {key: value for key, value in receipt.items() if key != "digest"}
    if _sha256(_canonical(body)) != receipt.get("digest"):
        return {"verified": False, "reason": "receipt digest does not match its content"}

    entries = receipt.get("entries") or []
    if not entries:
        return {"verified": False, "reason": "receipt contains no ledger entries"}

    tenant_id = receipt.get("tenant_id")
    user_id = receipt.get("user_id")
    previous_seq = 0
    for item in entries:
        absent = [field for field in (*_ENTRY_KEYS, "entry_hash") if field not in item]
        if absent:
            return {
                "verified": False,
                "reason": f"ledger entry {item.get('seq')} is missing {', '.join(absent)}",
            }
        if item.get("tenant_id") != tenant_id or item.get("user_id") != user_id:
            return {"verified": False, "reason": "receipt mixes entities"}
        if not isinstance(item.get("seq"), int) or item["seq"] <= previous_seq:
            return {"verified": False, "reason": "ledger sequence is not increasing"}
        previous_seq = item["seq"]
        entry_body = {key: value for key, value in item.items() if key != "entry_hash"}
        if _sha256(_canonical(entry_body)) != item.get("entry_hash"):
            return {"verified": False, "reason": "a ledger entry has been modified"}

    if entries[-1]["entry_hash"] != receipt.get("ledger_head"):
        return {"verified": False, "reason": "receipt head does not match its last entry"}

    if receipt.get("key_present_now"):
        return {"verified": False, "reason": "the key is present: this entity is readable"}
    if receipt.get("atoms_readable"):
        return {"verified": False, "reason": "sealed atoms are still readable"}

    if anchor:
        wanted = int(anchor.get("count", 0))
        head = str(anchor.get("head", ""))
        if wanted > int(receipt.get("ledger_anchor", {}).get("count", 0)):
            return {"verified": False, "reason": "anchor is newer than the receipt"}
        if wanted and entries[0]["seq"] > wanted:
            return {"verified": False, "reason": "the anchored entry is missing"}
        found = [item for item in entries if item["seq"] == wanted]
        if wanted and (not found or found[0]["entry_hash"] != head):
            return {
                "verified": False,
                "reason": "the ledger was rewritten before its head was published",
            }

    return {"verified": True, "reason": "", "entries": len(entries)}
