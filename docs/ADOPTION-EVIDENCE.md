# Evidence that a large company needs this

This file is a plan, not proof. No large company has endorsed InfinityDB yet.
Do not put a logo or a quote here until a real company gives written permission.

## What counts as proof

A buyer or investor will look for evidence in this order:

1. A named company runs InfinityDB on a real workload.
2. The company measured a before/after result and will say so in writing.
3. The company pays or signs a letter of intent.
4. The company asks for a feature that only InfinityDB provides, such as an
   offline erasure receipt that survives a backup restore.

## Why a large company may need it

These are requirements, not endorsements:

- GDPR and EU AI Act records: a company must show what data it held and that a
  deletion request was carried out. An offline receipt is evidence.
- Backups: a deletion that disappears after a restore is a compliance gap.
- Vendor risk: a memory layer that calls a model or a vendor on every read adds
  cost and a data-flow review.
- Audit: a third party can verify a bundle without access to the database.

The regulatory mapping is in [PAPER.md](PAPER.md) and [COMPLIANCE.md](COMPLIANCE.md).
Those are analysis, not customer proof.

## How to get the proof

1. Pick one workload: support transcripts, codebase memory, or tool logs.
2. Run the 30-minute pilot in [DESIGN_PARTNERS.md](DESIGN_PARTNERS.md) with one
   real company.
3. Measure recall@10, answer-in-context, ingest time and latency on their data.
   Keep the raw rows.
4. Ask for a one-page letter of intent or a paid pilot. Publish it only with
   written permission.
5. Repeat until at least two companies have a working integration.

## Letter of intent template

> [Company] has evaluated InfinityDB on [workload] with [N] records. We
> measured [metric] before and [metric] after. We intend to [continue the pilot
> / integrate in staging] subject to [condition].

The template is empty on purpose. A filled template with a real name and a real
measurement is proof. An empty one is not.

## Rules

- Never invent a customer, a logo, a quote or a usage number.
- Label every claim Measured, Shipped or Thesis.
- A failed pilot is still evidence. Record it.
