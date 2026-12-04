# Erasure that survives a restore

The page a security reviewer reads second. The first question is "is it
encrypted"; the second is "I deleted a user, then restored last night's backup —
is the user back?"

Until this module existed the honest answer was "yes, partly". `shred_entity()`
deletes the DEK, which makes the ciphertext unreadable in that process on that
filesystem. A backup taken before the shred contains the keyring *and* the
ciphertext, so a restore brings both back.

## How it works

```
erase(user) ──► ledger.append(revocation)  ──fsync──►  keyring: DELETE dek
                 (hash-chained, append-only)                    │
                                                                ▼
restore ──► open ──► reconcile() ──► any key the ledger says was revoked is
                                      deleted again, before reads are served
```

1. **Write-ahead.** The revocation is durable before the key is touched. A crash
   between the two leaves a ledger entry whose delete still has to happen, which
   `reconcile()` finishes — the safe direction of failure.
2. **Hash-chained.** Each entry hashes its predecessor. Editing any historical
   line breaks the chain from that point, and `verify()` names the entry.
3. **Fingerprint, not key.** `key_fingerprint(dek)` is 16 hex characters of
   SHA-256, recorded before destruction, so a receipt can name the key that was
   erased without ever storing it.
4. **Offline receipts.** `verify_receipt()` needs no key, no database and no
   `cryptography` install: it recomputes a canonical-JSON digest, checks each
   entry's own hash, checks the receipt's head matches its last entry, and
   refuses when the key is present or any sealed atom is still readable.

## Use

```python
from infinitydb.crypto import SovereignVault

vault = SovereignVault(db, keyring_path=keys, ledger_path="erasures.jsonl")
vault.add("I live in Berlin.", "alice")

receipt = vault.erase_with_ledger("alice", reason="dsar-2026-11")
# later, in the process that opens a restored database:
vault.reconcile_erasures()          # {"revoked_entities": 1, "re_shredded": 1, ...}
```

```python
from infinitydb.erasure import verify_receipt
verify_receipt(receipt)             # {"verified": True, "reason": "", "entries": 1}
```

Run the whole sequence yourself, including the restore, in one command:

```bash
python -m infinitydb.erase_demo     # needs: pip install "infinitydb-ai[crypto]"
```

Ship `erasures.jsonl` wherever the backups go. It is a plain text file with no
key material in it, and it is the only thing that has to outlive a restore.

## Limits, stated

- **The ledger cannot detect its own rollback.** Restore an old ledger next to
  an old backup and the revocation is gone. `ErasureLedger.anchor()` returns
  `{count, head}`; publish it somewhere the restore cannot reach (a ticket, an
  audit log, an email to the DPO) and pass it to `verify()` / `verify_receipt()`
  to catch truncation. This is asserted in `tests/test_erasure_durability.py`:
  a truncated ledger verifies clean *without* an anchor.
- **Revocation is not a permanent ban on the id.** A later write by the same
  entity creates a new DEK, which is right for a new session and wrong for a
  DSAR closure. Check `ErasureAttestor.is_revoked()` before writing if the
  second case applies.
- **Sealed retrieval is still unmeasured.** This module changes deletion, not
  ranking; the vault's own recall path is a compliance mode, as documented in
  `AUDIT.md` and the strategy artifact.
