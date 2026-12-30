# Compliance mapping

The page a buyer's compliance officer reads after the security reviewer. It maps
one specific regulatory duty — keeping records you can prove, and deleting data
you can prove you deleted — onto primitives that exist in this repository.

**What this page is not.** InfinityDB is not certified, audited or "compliant"
with anything. There is no SOC 2 report, no ISO/IEC 42001 certificate and no
notified-body opinion, and nothing here should be represented as one. What ships
is *evidence*: artefacts a third party can check without access to your database
and without trusting the operator. Whether that evidence satisfies an obligation
is a decision for your lawyer, your auditor and your notified body.

Claims use the same labels as [`POSITIONING.md`](POSITIONING.md): **Shipped**,
**Measured**, **Thesis**.

## The duty: EU AI Act record-keeping

Article 12(1) of Regulation (EU) 2024/1689 requires that high-risk AI systems
"technically allow for the automatic recording of events (logs) over the lifetime
of the system". Article 12(2) defines the purpose rather than an event
catalogue: the logs must enable identifying risky situations and substantial
modifications, post-market monitoring (Art. 72) and monitoring of operation
(Art. 26(5)). Article 19(1) requires providers to keep those logs, where under
their control, for a period appropriate to the intended purpose and at least six
months; Article 26(6) sets the same floor for deployers.

Application dates: **2 December 2027** for Annex III high-risk systems and
**2 August 2028** for Annex I, after the 2026 Digital Omnibus amendment.

The duty and the difficulty are not the same thing. Logging is easy. The hard
part is that an audit asks *later*, from outside, about a system someone else
operated — and a log the operator could have edited is worth nothing.

## The other duty, which points the opposite way

GDPR Article 17 requires erasure on request, without undue delay. So the same
system must keep records for at least six months **and** destroy a person's data
when asked. Most implementations resolve this by keeping the log and deleting
the payload, or by deleting the log and losing the evidence. Neither survives a
question from an auditor and a question from a data subject in the same week.

This is the tension the repository was built around, and it is the product.

## What ships

| Duty | Primitive | Status | Where |
| --- | --- | --- | --- |
| Record events over the lifetime, in one order | Append-only L0 transcript log; hybrid logical clock stamps with `UNIQUE (user_id, stamp)`; `verify_total_order()` re-checks the order (parse, duplicates, Python-vs-SQLite agreement, orphans) | **Shipped** | `infinitydb/hlc.py`, `InfinityDB.timeline()` |
| Prove a record was not edited after the fact | SHA-256 proof per fact over the source text and its raw-log range; `get_proof()` fails on tampering | **Shipped** | `infinitydb/core/`, `verify_proof()` |
| Answer "what did it know on the 3rd" | Bi-temporal `as_of()` recall — the valid-time and recorded-time version in force at a date, not today's value | **Shipped** | `docs/API.md`, `as_of()` |
| Hand a third party a checkable record | `export_bundle()` → digest; `verify_bundle(bundle, anchor=…)` re-derives every digest from the bundle alone, no database | **Shipped**, **Measured** | `docs/AUDIT.md` |
| Detect deletion or reordering between two exports | Anchor the digest outside the operator's control (git commit, append-only log, email to the counterparty); a later bundle that no longer matches proves the record changed | **Shipped**; anchor storage is the customer's | `docs/AUDIT.md` |
| Erase a person, provably | `delete_user()` per-layer counts, or `SovereignVault.erase_with_ledger()` → receipt `oams-erasure-receipt/1.0` | **Shipped** | `docs/ERASURE.md`, `infinitydb/erasure.py` |
| Erasure that survives a backup restore | Write-ahead revocation in a hash-chained append-only ledger, `fsync`ed before the key is deleted; the sealed vault replays it on `recall()` and open, and a file-backed plaintext store replays its sidecar `\u003cdb>.erasures.jsonl` on open | **Shipped**, with the failing test asserting the vulnerability first | `tests/test_erasure_durability.py`, `tests/test_erase_adversarial.py` |
| A deletion receipt a third party can verify offline | `verify_receipt()` needs no key, no database and no `cryptography` install | **Shipped** | `infinitydb/erasure.py` |
| Erasure that does not destroy the audit trail | Proofs are over ciphertext, so `verify_proof()` still answers after a shred; reads return `[shredded]` and are counted | **Shipped** | `docs/SPEC_CONFORMANCE.md` |
| Per-tenant separation an auditor can see | One file per tenant with the tenant id stamped into the file's metadata; a file stamped for another tenant is refused before construction | **Shipped** | `infinitydb/tenancy.py` |

**Measured**, from `scripts/measure_audit.py` on Linux 6.1 x86_64, Python 3.12.3:
100 facts export in 3.2 ms and verify in 2.2 ms at 537 bytes/fact; 5,000 facts
export in 125.6 ms and verify in 91.0 ms at 536 bytes/fact. Both linear in fact
count. Raw output: [`audit_cost.json`](audit_cost.json).

## The shape of the answer

For one data subject, the bundle of artefacts is:

1. an **anchored export** taken before the erasure — proving what was stored;
2. the **erasure receipt** — proving the payload is gone, naming the destroyed
   key by fingerprint only;
3. a **re-verification after the next restore** — proving the erasure was not
   undone by a backup.

Points 1 and 2 answer the two duties without contradicting each other: the
record survives, the person's data does not.

## Not covered — read this before a sales call

- **No retention enforcement.** The repository does not implement a retention
  scheduler, a legal-hold flag, or a six-month floor. Retention is operator
  policy; the artefacts make it *checkable*, not automatic.
- **No general AI-event log.** L0 records conversations, memory writes,
  supersessions and erasures. It is not a log of every model call, tool call or
  inference the way a tracing product is. Pair it with one if Article 12 is read
  to cover those events.
- **History rewritten before the first export is undetectable.** Only an anchor
  recorded at the time catches it.
- **The ledger cannot detect its own wholesale rollback.** Publish
  `ErasureLedger.anchor()` somewhere the restore cannot reach.
- **Revocation is not a permanent ban on the entity id.** A later write creates a
  new DEK. Check `is_revoked()` before writing if a DSAR closure requires it.
- **Nothing is signed.** No PKI, no trust root, no "verified by InfinityDB"
  claim; the anchor comparison is what carries the guarantee.
- **Sealed retrieval quality is unmeasured.** The `[crypto]` vault's own ranking
  path is a compliance mode, not a faster one — stated in
  [`SPEC_CONFORMANCE.md`](SPEC_CONFORMANCE.md).
- **No certification, no audit report, no DPIA template.** ISO/IEC 42001 and SOC 2
  both need organisational controls this repository cannot supply.

## Thesis, clearly labelled

That a verifiable *erasure receipt* plus an *anchored record* is what regulated
buyers will ask for once Article 12 obligations apply, and that no memory product
sells it today. This is a thesis, not a measurement: no customer has bought it
yet, and the first paid deployment is what would turn it into evidence.
