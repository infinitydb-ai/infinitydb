# Verifiable deletion for agent memory

## A receipt, a write-ahead ledger and a conformance suite

**Status:** Shipped design and tests. This is a technical paper, not a legal
opinion and not a certification. Claims are labelled **Shipped**, **Measured**
or **Thesis**. No external audit, customer or revenue is claimed.

## Abstract

Agent memory stores facts about people. Two duties point in opposite directions:
a regulator or auditor asks the operator to prove what it kept and when
(**record-keeping**), while a data subject asks the operator to destroy their
data on request (**erasure**). A log the operator can edit is weak evidence. A
deletion the operator cannot prove is weak compliance.

This paper describes a design that answers both with artefacts a third party can
check without a key, without the database and without trusting the vendor. The
design has four parts: (1) an append-only, hash-chained write-ahead erasure
ledger; (2) two erasure paths, row deletion for a plaintext SQLite store and key
destruction for a sealed vault; (3) an offline-verifiable receipt format,
`oams-erasure-receipt/1.0`, with an independent verifier and negative test
vectors; and (4) an adversarial deletion suite that tries to recover a canary
token through every storage path, including restore of an old database file and
an old keyring. We map each part to GDPR and EU AI Act duties and state the
limits plainly.

## 1. Problem

Large language model agents keep memory across sessions: preferences, locations,
health details, account facts. The memory is often a database row or a vector.
Deletion is usually `DELETE` plus a promise. That answer fails four questions:

1. **The backup question.** Restore last night's snapshot. Is the person back?
2. **The derived-data question.** Did the deletion reach FTS indexes, dense
   vectors, consolidation evidence, caches and the write-ahead log?
3. **The proof question.** What does the operator hand an auditor who does not
   trust the operator?
4. **The audit-trail question.** How is the deletion recorded without keeping
   the deleted personal data?

For a plaintext store, a pre-delete backup contains the fact. For an encrypted
store with per-entity keys, a pre-delete backup contains the key. In both cases
the deletion lives only in the live state, so a restore undoes it.

## 2. Design

### 2.1 Write-ahead revocation

The core idea is to write the revocation somewhere the restore does not reach
**before** the data or key is destroyed. The ledger is append-only JSON lines.
Each entry carries `seq`, `prev`, `ts`, `tenant_id`, `user_id`,
`key_fingerprint`, `reason` and `entry_hash`. `entry_hash` is SHA-256 over the
canonical JSON of the other fields. `prev` is the previous entry's hash. Each
append fsyncs. Editing any historical line breaks the chain.

On open (plaintext store) or before a read (sealed vault), the system replays
the ledger: every entity the ledger says was revoked is deleted again. A crash
between the ledger write and the data/key operation leaves a revocation whose
work still has to happen. That is the safe direction of failure.

### 2.2 Two erasure paths

**Plaintext store.** `InfinityDB.delete_user()` deletes rows from all L0-L6
tables and derived tables, clears recall caches, and runs
`PRAGMA wal_checkpoint(TRUNCATE)` so old page images do not linger in the WAL.
A file-backed SQLite store keeps its ledger at `<db>.erasures.jsonl`, beside the
database file. Restoring an older database file then replays the ledger on open.

**Sealed vault.** `SovereignVault` keeps one AES-256-GCM data encryption key per
`(tenant_id, user_id)` in a keyring file separate from the memory database.
Ciphertext is bound to its owner with associated data. `erase_with_ledger()`
appends the revocation, fsyncs, then deletes the key. `recall()` re-applies
revocations before serving reads, so a restored old keyring cannot decrypt a
revoked entity even if the caller did not run `reconcile_erasures()`. A
per-fact SHA-256 proof is over the ciphertext, so `verify_proof()` still answers
after the key is gone. Reads return `[shredded]` and count the masked rows.

**Rust event log.** The event log stores `sha256:<hex>` for `remember` event text
instead of plaintext. `delete_memory` removes the memory-table plaintext, and
the hash chain still verifies.

### 2.3 Receipt

An erasure receipt is JSON under version `oams-erasure-receipt/1.0`. It carries
the tenant and user id, the deleted key's fingerprint (16 hex characters of
SHA-256, recorded before destruction, never the key), the ledger entry or
entries for the entity, the ledger head and anchor, the atom count, the readable
atom count (must be zero), whether the key exists now (must be false), and a
SHA-256 digest over canonical JSON of every other field.

`verify_receipt()` needs no key, no database and no `cryptography` install. A
second implementation, `conformance/verify.py`, imports nothing from the project.
Seventeen vectors in `conformance/vectors/` cover field renames, dropped fields,
unknown versions, edited entries, mixed entities, non-increasing sequence,
rewritten ledgers behind an anchor, and receipts that admit a surviving key or
readable atom. Both implementations must agree on every vector; the build fails
if they do not.

The receipt is intentionally unsigned. A signature would add a trust root that
must itself be managed. The receipt proves internal consistency; a published
ledger anchor proves the ledger was not rewritten after publication.
Producer-reported fields such as `atoms_readable` catch editing, not lying.

### 2.4 Anchors and rollback

A ledger cannot detect its own wholesale rollback: restore an old ledger next to
an old backup and the revocation is gone. `ErasureLedger.anchor()` returns
`{count, head}`. Publishing that value in a ticket, an audit log, or an email to
a data protection officer makes truncation detectable. Without an anchor, an
unanchored receipt is self-consistent. The tests assert this limit rather than
hide it.

## 3. Evaluation

### 3.1 Adversarial deletion suite

`tests/test_erase_adversarial.py` writes a unique canary token for one user,
erases that user, then tries to recover the token through each path:

- API recall and every raw SQL table;
- FTS indexes, derived tables, dense vectors and consolidation evidence;
- the closed database file and a copy of the WAL;
- a pre-delete plaintext backup restore;
- an audit receipt and export bundle;
- `SqliteStorage` tables, FTS and file;
- the sealed vault with and without reconcile, including a restored old keyring;
- receipt, ledger and keyring contents.

`rust/infinity-engine/tests/events.rs` checks the Rust event log. The focused
deletion, receipt, vector and challenge suite reports 76 passing tests in the
current tree, with no expected-failure markers. This is an internal measurement
on one Linux host, not an independent audit. Independent attackers are tracked
in [`CHALLENGE.md`](CHALLENGE.md); at the time of writing no external attacker
has submitted a result.

### 3.2 Public deletion challenge

`infinitydb.challenge_server` exposes one endpoint: submit a fact, receive a
receipt and an evidence zip holding the sealed store, keyring, receipt, ledger
and a verifier note. Each try uses a fresh temporary directory that is erased
and removed before the response. Downloads are kept in memory for ten minutes
and are single-use. Secret text is not logged.

## 4. Mapping to GDPR

This is a technical mapping, not legal advice. Whether an artefact discharges a
duty depends on the controller, the processing and the supervisory authority.

| GDPR duty | What the design provides | Status |
| --- | --- | --- |
| Art. 5(1)(e) storage limitation | Row deletion and key destruction remove the payload; the receipt records what was removed and when | **Shipped** |
| Art. 5(2) accountability | Offline-verifiable receipt and attestation pack; a third party can re-check the evidence | **Shipped** |
| Art. 17 right to erasure | `delete_user()` or `erase_with_ledger()`; deletion survives restore of the store and old keyring through the ledger | **Shipped** |
| Art. 25 data protection by design and default | Per-entity keys, sealed mode with no plaintext on disk, deletion as a first-class path | **Shipped** |
| Art. 30 records of processing | The ledger records the fact of erasure without storing the erased fact or key | **Shipped** |
| Art. 32 security of processing | AES-256-GCM per entity; separate keyring; no external calls on the core path | **Shipped** |
| Art. 33 breach notification | Per-fact proofs and tamper detection show what changed; the system does not detect a breach for you | **Partial** |

Art. 17 requires erasure "without undue delay". The design gives a fast
technical erasure and evidence. It does not decide whether a legal exception to
erasure applies. That decision belongs to the controller.

A DSAR closure can also require refusing a later write for the same identifier.
The library records revocation and exposes `is_revoked()`, but a new write
creates a new key. The application must gate writes for a closed request.

## 5. Mapping to EU AI Act

Regulation (EU) 2024/1689 sets record-keeping and data-governance duties for
high-risk AI systems. Application dates quoted here follow this project's
compliance page after the 2026 Digital Omnibus amendment: 2 December 2027 for
Annex III high-risk systems and 2 August 2028 for Annex I. Check the current
text with counsel before relying on a date.

| AI Act provision | What the design provides | Status |
| --- | --- | --- |
| Art. 10 data governance | Per-fact provenance and deletion path for personal data in memory | **Shipped** (technical part only) |
| Art. 12 automatic recording of events (logs) | Append-only L0 transcript log; hybrid logical clock order; per-fact SHA-256 proofs; deletion events recorded in the ledger | **Shipped**, limited scope |
| Art. 13 transparency to deployers | Audit export bundle, erasure receipt and attestation pack a deployer can check offline | **Shipped** |
| Art. 15 accuracy, robustness and cybersecurity | Integrity proofs, tamper detection; answer accuracy is not claimed by this paper | **Partial** |
| Art. 19 provider log retention | Logs and proofs remain verifiable after a payload erasure; retention duration itself is operator policy | **Partial** |
| Art. 26(5)-(6) deployer monitoring and log retention | `verify_total_order()`, `verify_bundle()`, `verify_receipt()`; no scheduler enforces a retention period | **Partial** |
| Art. 72 post-market monitoring | Export and anchor comparison can show what changed between two points in time | **Partial** |

Two honest gaps remain. First, InfinityDB is a memory layer, not a full AI
event logger: it records conversations, memory writes, supersessions and
erasures, not every model or tool call. An Article 12 reading that covers those
events needs a tracing system too. Second, the repository enforces no retention
period. It makes retention and deletion checkable; it does not run a retention
schedule.

## 6. Limits

- The ledger cannot detect its own rollback. Publish the anchor.
- Revocation is not a permanent ban on the entity id. Gate later writes.
- Receipts are unsigned. No PKI, no trust root.
- `atoms_readable` is producer-reported. The receipt catches edits, not lies.
- Outside copies (model provider logs, other services, un-restored backups) are
  out of scope; the user-facing text states this.
- No SOC 2, ISO/IEC 42001 or notified-body opinion exists.
- Sealed retrieval quality is unmeasured; sealed mode is a compliance path, not
  a ranking claim.

## 7. Reproduce

```bash
pip install -e ".[crypto,dev]"
bash conformance/run.sh
```

The receipt format is in [`RECEIPT-SPEC.md`](RECEIPT-SPEC.md), the protocol in
[`DELETION-SPEC.md`](DELETION-SPEC.md), the adversarial paths in
[`ERASURE.md`](ERASURE.md), and the open challenge results in
[`CHALLENGE.md`](CHALLENGE.md).

## 8. Thesis

**Thesis.** Regulated buyers will ask for a verifiable erasure receipt and an
anchored record once AI Act record-keeping duties apply, and memory products
that cannot prove deletion will lose procurement reviews. This is a thesis, not
a measurement: no customer has bought the design yet. The first paid deployment
and the first independent attacker results would turn it into evidence.
