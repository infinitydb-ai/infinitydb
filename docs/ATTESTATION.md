# Erasure attestation: the pack you sell

The library is free. The buyer will never install it. What a compliance team can
actually forward to their auditor is a folder describing one deletion event, and
that folder is the thing this page is about.

`infinitydb-attestation build` performs the erasure and writes the pack;
`infinitydb-attestation verify` checks one, with no key, no database and no
`cryptography`, so the check runs on any machine the auditor has.

```bash
pip install "infinitydb-ai[crypto]"

infinitydb-attestation build \
  --db sealed.db --keys keys.db --ledger erasures.jsonl \
  --subject alice --client "Acme Bank" --reason dsar-2026-12 \
  --out ./attestation-acme-2026-12

infinitydb-attestation verify ./attestation-acme-2026-12
```

## What is in the pack

| File | What it is |
|---|---|
| `ATTESTATION.md` | The client-facing report: instruction, what was done, what was observed, and the four things that were **not** observed |
| `receipt.json` | The deletion receipt, `oams-erasure-receipt/1.0`, verified by [RECEIPT-SPEC.md](RECEIPT-SPEC.md) |
| `anchor.json` | The ledger anchor before and after this erasure. Publish `ledger_anchor` somewhere the backups cannot reach |
| `transcript.txt` | The command's factual log: both anchors, the ledger verification result, the receipt verification result, the full receipt |
| `manifest.json` | SHA-256 of every other file, so the pack can be shown unaltered. It does not list itself |

## The engagement, stated honestly

**Scope.** One store, one subject, one erasure event, one pack. Priced per event.

**Delivered.** The folder above, a walkthrough of `verify` on a machine of the
client's choosing, and the published anchor text for their ticket or DPO email.

**Not delivered, and not implied.** Any statement about their backups,
replicas, log archives or third-party processors. Any claim that the erasure
satisfies a specific legal obligation. Any certification, seal or opinion. The
report says all four of those in its own words, because a pack that overclaims
is worse than no pack.

**The obvious upsell.** The restore test. `python -m infinitydb.erase_demo`
proves that a deletion survives a restore of a store this library opens; doing it
against the client's own backup system, on their infrastructure, with their
snapshot tooling, is a second engagement and the one their auditor will ask for.

## Why this exists before the hosted product

It is the shortest honest path from the primitives that already ship to money:
no hosting, no install on the client side, no account, no sales team, and the
output is a document their process already knows what to do with. Each pack is
also a case study, which is the asset the seed round is actually missing.
