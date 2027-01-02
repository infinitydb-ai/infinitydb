# Invention disclosure: verifiable memory erasure and provenance

Status: draft for a provisional patent application. This is a technical
disclosure, not a filed patent and not legal advice. A patent attorney must do a
prior-art search and write the claims.

Date: 2027-01-02. Inventor: [owner to confirm].

## Problem

Agent memory stores keep facts derived from user text. Two claims are hard to
prove after the fact:

1. A deletion removed the user's data from every copy, including a backup that
   is restored after the deletion.
2. A recalled fact came from a specific source passage, and the record has not
   been edited since it was written.

Existing systems rely on the operator's word or on deleting rows in a live
database. They do not give an offline verifier a receipt that survives a
restore, and they do not bind each fact to its source text with a hash chain.

## Mechanisms

### 1. Sidecar erasure ledger replayed on open

Each store keeps a write-ahead ledger file next to the database
(`<db>.erasures.jsonl`). A deletion writes a revocation record to the ledger
before it removes rows. When the database is opened, and before a sealed vault
reads, the engine replays the ledger and removes any row that matches a revoked
scope. A restored backup therefore cannot bring erased data back.

This is distinct from deleting rows in the live database. The ledger is the
source of truth for deletion and is replayed on every open and on every sealed
read.

### 2. Offline verifiable erasure receipt

`delete_user()` returns a receipt. The receipt binds the erased scope, the
store identity, the count of removed rows, the time, and a hash chain over the
record. A third party can verify the receipt offline with no dependency on the
product and no access to the database. A conformance suite publishes fixed
vectors so another implementation can check the format.

### 3. Per-fact provenance chain

Every fact stores a SHA-256 proof over the fact text and the range of the raw
source log it came from. `get_proof()` recomputes the hash and fails on
tampering. An audit bundle exports the facts, proofs and a hash chain over the
whole record. An outside party can verify the bundle against an anchored digest.

### 4. Zero-model extraction and turn-window recall

Facts are extracted by deterministic local rules. Retrieval ranks turn windows
by lexical scores, importance and time decay, and never calls a model on the
write or read path. This keeps provenance exact because the stored text is the
source text.

### 5. Dual-clock point-in-time recall

Recall accepts an event time and a transaction time, so a query can ask what the
agent knew at a past moment without re-reading a full history.

## Prior art

Hash chains, write-ahead logs, tombstones and BM25 are each well known. The
novel part is the combination:

- a deletion ledger that is replayed on open and on sealed read, so a restored
  backup cannot resurrect erased data;
- a receipt that proves that replay to an offline verifier;
- a per-fact proof that binds the fact to its source passage;
- the whole path runs with no model call and no third-party dependency.

## Draft claims to give an attorney

1. A method that writes a revocation record to a sidecar ledger, removes rows,
   and replays the ledger on every open and sealed read to prevent restored
   backups from reviving erased data.
2. The method of claim 1 that emits a receipt binding the scope, store identity,
   removed count, time and a hash chain, verifiable offline.
3. The method of claim 1 that stores a per-fact hash over the fact and source
   range and fails a proof check on tampering.
4. The method of claim 1 that computes recall without a model call on the write
   or read path.

## Next steps

1. Prior-art search for deletion ledgers, crypto-shredding receipts and backup
   replay.
2. File a provisional application before any public disclosure that adds new
   matter.
3. Have an attorney rewrite the claims. Do not describe this document as a
   granted patent.
