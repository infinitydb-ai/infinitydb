# Deletion specification

**Status: Shipped.** This document is the entry point for verifiable deletion in
InfinityDB. The receipt format is normative in
[`RECEIPT-SPEC.md`](RECEIPT-SPEC.md). The tests named here are the conformance
suite.

Claims use the labels **Measured**, **Shipped** and **Thesis**. Nothing in this
document is a certification or a legal opinion.

## 1. Scope

This specification covers how a stored fact for one entity `(tenant_id, user_id)`
is removed and how a third party checks that removal without a key, without the
database and without trusting the operator.

It covers two stores:

- **Plaintext store** — `InfinityDB` on a SQLite file (the default engine).
- **Sealed vault** — `SovereignVault` with per-entity AES-256-GCM keys in a
  separate keyring.

It also covers the Rust event log rule for `remember` events.

It does **not** cover copies in model provider logs, copies in other services,
or backups and replicas that are outside the operator's restore path.

## 2. Erasure protocol

### 2.1 Plaintext store (`InfinityDB`)

1. `delete_user(user_id)` appends a revocation to the sidecar ledger
   `<db>.erasures.jsonl` and fsyncs it. This happens **before** any row is
   deleted. The sidecar is outside the database file.
2. `delete_user()` deletes the user's rows from `l0_logs`, `l1_atoms`,
   `l1_atoms_fts` (by trigger), `l1_turn_windows`, `l2_episodes`, `l3_persona`,
   `l4_policies`, `l5`/feedback state, consolidation tables, clocks, procedures,
   entity edges, outcomes, write counts, relations and dense vectors.
3. Recall caches are cleared.
4. On a file-backed SQLite store, `PRAGMA wal_checkpoint(TRUNCATE)` runs so WAL
   frames do not keep old page images.
5. On every open, `InfinityDB` reads the sidecar ledger and repeats the row
   deletion for each revoked user. Restoring an older database file therefore
   does not bring the user back.

### 2.2 Sealed vault (`SovereignVault`)

1. `erase_with_ledger(user_id)` appends a revocation to the hash-chained
   `ErasureLedger` and fsyncs it **before** the key is touched.
2. The entity's data encryption key is deleted from the keyring. The ciphertext
   stays, but it cannot be decrypted.
3. A receipt (`oams-erasure-receipt/1.0`) is issued. It names the destroyed key
   by a 16-hex SHA-256 fingerprint only, never by value. See
   [`RECEIPT-SPEC.md`](RECEIPT-SPEC.md).
4. With a ledger configured, `recall()` re-applies recorded revocations before
   serving reads. A restored old keyring therefore cannot decrypt a revoked
   entity even if the caller did not call `reconcile_erasures()`.
5. `verify_proof()` still verifies because proofs cover the ciphertext, not its
   readability.

### 2.3 Rust event log

`append_tx` stores `sha256:<hex>` for `remember` event text instead of
plaintext. Deleting the memory removes the plaintext from the memory table. The
event chain and replay still verify.

## 3. Receipt format

Normative: [`RECEIPT-SPEC.md`](RECEIPT-SPEC.md), version
`oams-erasure-receipt/1.0`.

An independent verifier that imports nothing from `infinitydb` lives in
[`conformance/verify.py`](../conformance/verify.py). The 17 negative and
positive vectors in [`conformance/vectors/`](../conformance/vectors/) are data,
not Python fixtures, so another project can test its own verifier against them.

## 4. Conformance suite

| Check | Test file |
| --- | --- |
| Receipt field set, digest, refusal cases | `tests/test_receipt_conformance.py` |
| Independent verifier agrees on every vector | `tests/test_conformance_vectors.py` |
| Adversarial deletion paths (API, SQL, FTS, WAL, backup restore, sealed vault, old keyring, receipt, ledger) | `tests/test_erase_adversarial.py` |
| Durable erasure and the stated ledger limits | `tests/test_erasure_durability.py` |
| Offline attestation pack build and verify | `tests/test_attestation.py` |
| Public deletion challenge server | `tests/test_challenge_server.py` |
| Rust event log leaves no plaintext | `rust/infinity-engine/tests/events.rs` |

Run the whole suite:

```bash
pip install -e ".[crypto,dev]"
python conformance/make_vectors.py --check
python -m pytest -q tests/test_receipt_conformance.py \
  tests/test_conformance_vectors.py tests/test_erase_adversarial.py \
  tests/test_erasure_durability.py tests/test_challenge_server.py -rxX
```

Or use the wrapper: `bash conformance/run.sh`.

`conformance/run.sh` fails if any vector drifted, if the independent verifier
and the in-package verifier disagree, or if any adversarial path recovers a
canary token.

## 5. Limits

These are stated because the suite cannot remove them:

- **The ledger cannot detect its own rollback.** Restore an old ledger together
  with an old backup, and the revocation is gone. Publish
  `ErasureLedger.anchor()` somewhere the restore cannot reach and pass it to
  `verify()` or `verify_receipt()` to catch truncation.
- **Revocation is not a permanent ban on the id.** A later write by the same
  entity creates a new key. Callers that must refuse a closed request check
  `ErasureAttestor.is_revoked()` before writing.
- **Nothing is signed.** A receipt proves internal consistency and, with a
  published anchor, that the ledger was not rewritten after the anchor. It does
  not authenticate the machine that produced it.
- **Producer-reported fields stay producer-reported.** `atoms_readable` is the
  producer's own probe. The receipt catches editing, not lying.
- **No claim about outside copies.** Copies in model provider logs, other
  services, and backups not restored through this library are out of scope.

## 6. Versioning

- Receipt changes require a new `receipt_version`.
- Deletion protocol changes that alter the ledger entry fields require a new
  ledger format version. The field set is pinned by
  `tests/test_receipt_conformance.py`.
