# Erasure receipt format — `oams-erasure-receipt/1.0`

**Status: Shipped.** This document is normative for the receipt produced by
`infinitydb.erasure.ErasureAttestor.receipt()` and checked by
`infinitydb.erasure.verify_receipt()`. The conformance suite in
[`tests/test_receipt_conformance.py`](../tests/test_receipt_conformance.py)
fails when the implementation renames, drops or adds a field in this document,
so the file and the code cannot drift apart silently.

The words MUST, MUST NOT, SHOULD and MAY are used in their RFC 2119 sense.

## 1. What a receipt is for

A receipt is the document an operator hands to someone who does not trust the
operator: a data-protection officer, a customer's counsel, an auditor. It is
JSON, it is self-contained, and the recipient checks it with no key, no database
and no network.

It makes three claims, and the verifier checks all three:

1. A revocation for this `(tenant_id, user_id)` is recorded in the erasure
   ledger, and that record has not been edited since.
2. The key that protected the entity's sealed atoms is gone at the moment the
   receipt was issued.
3. No sealed atom belonging to that entity is readable any more.

It does **not** claim that the bytes are gone from the disk, that the store was
encrypted at rest, or that the receipt is signed. There is no signature and no
PKI; §7 states what that costs you.

## 2. Encoding

- UTF-8 JSON, one object per receipt.
- Verifiers MUST NOT depend on key order, whitespace or float formatting.
- The digest in §4 is computed over **canonical JSON**: object keys sorted
  lexicographically at every level, `,` and `:` as separators with no
  whitespace, non-ASCII characters emitted as UTF-8 (`ensure_ascii=False`). In
  Python:

  ```python
  json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
  ```

- Integers are integers. `seq` is a positive integer, never a string.

## 3. Fields

### 3.1 Receipt object

All fields are required. A verifier that finds one missing MUST refuse the
receipt, naming the missing field.

| Field | Type | Meaning |
|---|---|---|
| `receipt_version` | string | Exactly `"oams-erasure-receipt/1.0"`. Any other value is an unknown format. |
| `issued_at` | number | Unix time when this receipt document was produced. Not the erasure time — see `revoked_at`. |
| `tenant_id` | string | Tenant the erased entity belongs to. Non-empty. |
| `user_id` | string | The erased entity. Non-empty. |
| `key_fingerprint` | string or null | First 16 hex characters of SHA-256 over the DEK, recorded **before** destruction. `null` when no key existed. Never the key. |
| `revoked_at` | number | Unix time of the ledger entry that revoked the entity. |
| `ledger_seq` | integer | Sequence number of that ledger entry, counting from 1. |
| `ledger_head` | string | 64-character lowercase hex: the `entry_hash` of that ledger entry. |
| `ledger_anchor` | object | `{"count": integer, "head": string}` — the state of the whole ledger when the receipt was issued. `head` is `""` for an empty ledger. |
| `key_existed` | boolean or null | Whether a DEK was present when `erase()` ran. `null` only for receipts not produced by an erase call. |
| `key_present_now` | boolean | Whether a DEK for this entity exists at issue time. A receipt with `true` MUST NOT verify. |
| `atoms` | integer or null | Sealed atoms attributable to the entity, or `null` when the producer had no vault handle. |
| `atoms_readable` | integer or null | How many of those atoms decrypted at issue time. A receipt with a non-zero value MUST NOT verify. |
| `entries` | array | Every ledger entry for this entity, ascending by `seq`, at least one. §3.2. |
| `digest` | string | 64-character lowercase hex over every other field. §4. |

### 3.2 Entry object

Entries are verbatim ledger records with their own hash; a receipt MUST NOT
rewrite them, and a verifier MUST recompute each one.

| Field | Type | Meaning |
|---|---|---|
| `seq` | integer | 1-based position in the ledger. Strictly increasing across `entries`. |
| `prev` | string | `entry_hash` of the preceding entry, or `""` for the first entry in the ledger. |
| `ts` | number | Unix time of the revocation. |
| `tenant_id` | string | Must equal the receipt's `tenant_id`. |
| `user_id` | string | Must equal the receipt's `user_id`. |
| `key_fingerprint` | string or null | As §3.1. |
| `reason` | string | Free-text cause, e.g. `dsar`, `dsar-2026-11`. Not interpreted by the verifier. |
| `entry_hash` | string | 64-character lowercase hex: SHA-256 over canonical JSON of the entry **without** `entry_hash`. |

## 4. Digest

`digest = SHA-256(canonical_json(receipt without the digest field))`, lowercase
hex. The digest detects any edit to the receipt body, including to `issued_at`
and to the embedded entries. It does not authenticate the issuer: anyone who can
edit the receipt can also recompute the digest. The entry hashes and the
anchor comparison in §5 are what make a forgery fail.

## 5. Verification algorithm

A conforming verifier MUST perform these steps in this order and MUST stop at
the first failure. Output is `{"verified": bool, "reason": str, "entries": int}`
with `entries` present only on success; `reason` is a short English sentence
naming what failed, and is `""` on success.

1. **Version.** `receipt_version` equals `oams-erasure-receipt/1.0`. Otherwise
   refuse: unknown format versions are not best-effort parsed.
2. **Completeness.** Every field in §3.1 is present.
3. **Digest.** Recompute §4; compare in constant time or by plain equality.
4. **Entries present.** `entries` is a non-empty array.
5. **Entity binding.** Every entry's `tenant_id` and `user_id` equal the
   receipt's.
6. **Sequence.** Every `seq` is an integer and strictly greater than the
   previous entry's.
7. **Entry integrity.** For each entry, every field in §3.2 is present and
   `entry_hash` matches the recomputed hash of that entry's other fields.
8. **Head.** `entries[-1].entry_hash` equals `ledger_head`.
9. **Key gone.** `key_present_now` is false.
10. **Atoms unreadable.** `atoms_readable` is falsy (`0` or `null`).
11. **Anchor** (only when the verifier supplies one).
    - An anchor `count` greater than the receipt's `ledger_anchor.count` means
      the receipt predates the anchor: refuse.
    - If `entries[0].seq > anchor.count`, the anchored entry is not in the
      receipt: refuse.
    - Otherwise the entry whose `seq` equals the anchor's `count` MUST exist and
      its `entry_hash` MUST equal the anchor's `head`. This is the only step
      that catches a ledger rewritten *before* the receipt was issued, and it
      works only because the anchor was published somewhere the operator cannot
      rewrite.

## 6. Versioning rules

- A change to the meaning, type or presence of any field in §3 requires a new
  `receipt_version`. There are no breaking changes within `1.0`.
- A verifier MUST refuse versions it does not know. Silently ignoring an
  unknown version is what lets a renamed field slip through a compliance check.
- Adding a field changes the digest of every receipt, so producers MUST bump the
  version when they add one, and SHOULD keep the addition additive (new
  optional field) rather than a rename.

## 7. Limits, stated

- **Not signed.** A receipt proves internal consistency and, with an anchor,
  that the ledger was not rewritten after the anchor was published. It does not
  prove which machine produced it. Adding a signature adds a trust root that
  then has to be managed; that trade is deliberate.
- **The digest is not authentication.** It is an integrity check over the body.
- **An unanchored receipt is self-consistent.** Roll back the ledger to before
  the revocation, issue a receipt from that state, and a verifier with no anchor
  sees a clean receipt for a different history. This is asserted, not glossed:
  see the truncated-ledger case in
  [`tests/test_erasure_durability.py`](../tests/test_erasure_durability.py).
- **`atoms_readable` is producer-reported.** It is the producer's own probe of
  its own vault. A dishonest producer can lie about it; the receipt catches
  editing, not lying.
- **Receipts say nothing about replicas.** Deleting the DEK makes ciphertext
  unreadable where the key is gone. Backups that carry the old keyring are
  handled by `reconcile()` against the ledger, not by the receipt.

## 8. Conformance

`tests/test_receipt_conformance.py` implements this document as a test that runs
with the standard library only — no `cryptography`, no keyring file, no database:

| Case | Asserts |
|---|---|
| Field set | the produced receipt's keys are exactly §3.1, and each entry's keys exactly §3.2 |
| Version string | the shipped constant equals `oams-erasure-receipt/1.0` |
| Digest | independently recomputed from §2 and §4 |
| Happy path | `verify_receipt(receipt)["verified"] is True` |
| Rename | moving `ledger_head` to `head` and recomputing the digest is refused |
| Drop | removing a required field and recomputing the digest is refused, naming it |
| Unknown version | `2.0` with a valid digest is refused |
| JSON round-trip | `json.loads(json.dumps(receipt))` still verifies |

An implementation that renames `ledger_head` to `head` fails four of them. That
is the point: the format is a contract with the auditor, not an internal detail.

### 8.1 An independent verifier, and vectors as data

The suite above proves that the *producer* agrees with this document. It does not
help someone who does not trust the producer, so the format also ships as two
artefacts that stand on their own, in [`conformance/`](../conformance/README.md):

- **`conformance/verify.py`** — a second implementation of §5, standard library
  only, that imports nothing from `infinitydb` and can be copied into another
  repository unchanged. Exit codes: `0` verified, `1` refused, `2` not a receipt.
- **`conformance/vectors/*.json`** — 17 complete receipts, each a way one can be
  wrong (renamed field, dropped field, unknown version, edited entry, mixed
  entities, non-increasing seq, rewritten ledger behind a published anchor, and
  so on), with a manifest stating the verdict each must produce.

`tests/test_conformance_vectors.py` runs **both** implementations over every
vector and fails when they disagree, and `make_vectors.py --check` fails when the
committed vectors are not what the generator produces — so a vector cannot be
quietly edited to make a broken verifier pass. Compare `verified` and exit codes
across implementations, never the reason prose: §5 fixes the verdict, not the
wording.
