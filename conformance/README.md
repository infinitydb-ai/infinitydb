# Receipt conformance: verify our output without trusting us

An erasure receipt is worthless if the only software that can check it is the
software that produced it. This directory is the answer to the question a
data-protection officer or an acquiring engineer asks first: *"how do I know the
receipt is what it says it is?"*

```
conformance/
  verify.py        independent verifier — stdlib only, does not import infinitydb
  make_vectors.py  generates the vectors below, and fails if they drifted
  run.sh           drift check + receipt and adversarial deletion tests
  vectors/         17 receipts, each one a way a receipt can be wrong
```

## Verify a receipt

```bash
python conformance/verify.py receipt.json
# {"verified": true, "reason": "", "entries": 3}

python conformance/verify.py receipt.json --anchor 3:9f2c…
# anchor the head you published at erasure time: this is the only check
# that survives someone rewriting the ledger before issuing the receipt
```

Exit codes: `0` verified, `1` refused, `2` the input was not a receipt. Output is
JSON on stdout and nothing else, so it pipes.

`verify.py` is written from [`docs/RECEIPT-SPEC.md`](../docs/RECEIPT-SPEC.md) and
imports nothing from this project — no `cryptography`, no database, no package
install. Copy the file into your own repository if you prefer; it works there.

## The vectors

Every file in `vectors/` is a complete receipt, and `vectors/manifest.json` says
what a conforming verifier must conclude and why. They are receipts rather than
Python fixtures so a third party can feed them to *their* verifier:

| Vector | What must happen |
|---|---|
| `valid-single`, `valid-multi-entry` | accepted |
| `valid-with-anchor` | accepted when checked against the anchor published at erasure time |
| `renamed-field` | refused, naming `ledger_head` — a rename with a valid digest is the silent break |
| `dropped-field` | refused, naming `ledger_anchor` |
| `unknown-version` | refused: `2.0` is an unknown format, not a best effort |
| `digest-mismatch` | refused |
| `empty-entries` | refused: a receipt with no ledger entry proves nothing |
| `mixed-entities` | refused: one entry belongs to another user, whole chain rehashed |
| `seq-not-increasing` | refused: two entries claim seq 1 |
| `entry-edited` | refused: an entry body changed while the receipt digest still agrees |
| `head-mismatch` | refused: `ledger_head` does not name the last entry |
| `key-present` | refused: the receipt admits the key still exists |
| `atoms-readable` | refused: sealed atoms still decrypt |
| `anchor-newer` | refused: the verifier's anchor has more entries than the receipt recorded (rollback) |
| `anchor-rewritten` | refused: the ledger was rewritten consistently, and only the published anchor catches it |
| `anchor-entry-missing` | refused: the anchored entry is not inside the receipt |

Reason strings are *informational*: compare `verified` and the exit code, not the
prose. Two conforming verifiers word a refusal differently, and
`tests/test_conformance_vectors.py` therefore compares verdicts, not sentences.

## Regenerating

```bash
python conformance/make_vectors.py           # rewrite vectors/ and the manifest
python conformance/make_vectors.py --check   # what CI runs: fail on drift
```

CI runs the drift check, then both verifiers over every vector. If
`infinitydb.erasure.verify_receipt` and `conformance/verify.py` disagree, the
build fails: the spec is either ambiguous or one of them has a bug, and both are
release blockers.

## Adversarial deletion suite

The receipt vectors prove the format. The adversarial suite proves the erasure
paths themselves: it writes a canary token, erases the user, and tries to recover
the token from API recall, raw SQL tables, FTS indexes, dense vectors,
consolidation evidence, the closed database file, a WAL copy, a pre-delete
backup restore, an audit export, the sealed vault, a restored old keyring, and
the receipt, ledger and keyring files. The Rust event-log check is in
`rust/infinity-engine/tests/events.rs`.

```bash
pip install -e ".[crypto,dev]"
bash conformance/run.sh
```

`run.sh` runs the vector drift check, both receipt verifiers, and the
deletion, durability, attestation and challenge tests. Any recovered canary or
disagreement fails the run. The full protocol is in
[`docs/DELETION-SPEC.md`](../docs/DELETION-SPEC.md).

What the suite does not prove: it is an internal test run, not an independent
audit. External attacker results are tracked in
[`docs/CHALLENGE.md`](../docs/CHALLENGE.md).

## What this does not prove

- **Not a signature.** A receipt authenticates nothing about the machine that
  produced it. It proves internal consistency, plus, with a published anchor,
  that the ledger was not rewritten afterwards.
- **Producer-reported values stay producer-reported.** `atoms_readable` is the
  producer's own probe of its own vault. The receipt catches editing, not lying.
- **An unanchored receipt is self-consistent by construction.** Roll the ledger
  back, issue a receipt from before the revocation, and a verifier with no anchor
  sees a clean receipt for a different history. That limit is stated in
  [§7 of the spec](../docs/RECEIPT-SPEC.md) and demonstrated in the truncated
  ledger test, not hidden.
