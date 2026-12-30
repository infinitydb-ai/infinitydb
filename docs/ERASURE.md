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

## Adversarial deletion tests

`tests/test_erase_adversarial.py` writes a unique canary token for one user,
erases that user, then tries to recover the token through each path: API recall,
every raw SQL table, FTS indexes, the closed database file, a copy of the WAL,
a pre-delete backup restore, an audit receipt/export, the SqliteStorage backend,
and the sealed vault with and without reconcile. `rust/infinity-engine/tests/events.rs`
has the matching check for the Rust event log.

A passing test means that path did not give the fact back. A strict `xfail`
(or `#[ignore]` in Rust) is a path that currently **does** recover it:

| Path | Result |
| --- | --- |
| Core recall after delete, Bob's data intact | Pass |
| Core `l0_logs`, `l1_atoms`, `l1_atoms_fts`, `l6_proof`, persona, episodes, scoped policies | Pass |
| Core turn windows and their FTS | Pass |
| Core closed database file bytes | Pass |
| Audit receipt and export | Pass |
| SqliteStorage tables, FTS and closed file | Pass |
| Sealed vault with reconcile: masked, no plaintext on disk, receipt verifies | Pass |
| Sealed restore from backup followed by reconcile | Pass |
| Sealed receipt, ledger and keyring contain no fact or key | Pass |
| Core `recall_feedback` rows | Pass |
| Core `l1_procedures` rows (plaintext steps) | Pass |
| Core `l1_entity_edges` rows | Pass |
| Core `l1_consolidation` and `l1_consolidation_evidence` rows | Pass |
| Core `l1_outcomes` rows | Pass |
| Core `l1_clocks` rows when `writer_id` is on | Pass |
| Core `l1_write_counts` row | Pass |
| Core `l2_vectors` rows | Pass |
| WAL copy after delete (core and storage); erase runs `wal_checkpoint(TRUNCATE)` | Pass |
| Plaintext store: restoring a pre-delete backup replays the sidecar ledger on open | Pass |
| Sealed vault: restoring an old keyring is reconciled on `recall()` | Pass |
| Rust engine: `delete_memory`; `remember` events store only a SHA-256 hash of the text | Pass |

`delete_user()` and `SqliteStorage.delete_user_data()` remove derived rows and
truncate the WAL so old page images do not linger. A file-backed plaintext
store writes a write-ahead revocation to `<db>.erasures.jsonl` before it deletes
rows, and `InfinityDB` replays that ledger on open, so restoring an older
database file does not bring the user back. A sealed vault with a ledger
re-applies revocations on `recall()`, so restoring an old keyring does not
decrypt the entity even if the caller forgot to call `reconcile_erasures()`.
The Rust event log stores a SHA-256 hash for `remember` events, so deleted text
is not kept there.

The remaining limits are the ledger's own limits, not untested gaps: rolling
back the ledger together with the data is caught only by a published anchor,
and a later write can create a new key for the same entity id. Both are asserted
in `tests/test_erasure_durability.py`.

Run the suite with `pytest tests/test_erase_adversarial.py -rxX`; run the Rust
gap check with `cargo test --test events -- --ignored`.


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
