# Design-partner kit

This is the traction step. Code and benchmarks do not get you to a $30M
acquisition; a working integration inside a real stack does. This document is
the playbook for turning the five outreach emails into design partners.

## What a design partner gets

- One memory store for one workload (support transcripts, codebase memory, or
  tool logs — pick one, do not mix).
- A 30-minute walkthrough with the raw numbers measured on their data.
- A written scope before anything is invoiced.
- Their workload added to the benchmark harness, with raw rows committed, so the
  number is reproducible by anyone.

## What we measure on their data

Same metrics as the LoCoMo table, on their corpus:

- evidence recall@10
- answer-in-context
- ingest time
- p50 / p95 query latency
- token cost per 1,000 memories

Run on both the default engine and dense fusion. Compare against whatever they
use today (mem0, Zep, a vector store, or nothing). Label the result Measured,
with the date and host.

## The 30-minute pilot

1. Minute 0-5: confirm the workload and the question set (10-20 real questions).
2. Minute 5-15: ingest their data with `infinitydb` (single file, no service).
3. Minute 15-25: run recall, show hits, show the proof for one fact.
4. Minute 25-30: agree on the written scope and next step.

No LLM required for steps 1-3. If they want answer accuracy, add a reader model
and label it separately (small n, capability check, not a ranking).

## Follow-up email (send ~1 week after the first outreach)

Subject: Re: Auditable agent memory for [Company] — 20-minute walkthrough?

Hi [Name],

Following up on my note below. I can run the benchmark on a sample of your data
in 20 minutes and show the raw numbers — recall, latency, ingest time — on your
machine or mine. No LLM key needed on your side.

If it is not a fit, a one-line "no" is fine and I will stop.

— InfinityDB team, team@infinitydb.ai

## Case-study template (fill after a successful pilot)

Title: [Company] replaced [old approach] with InfinityDB for [workload]

- Workload: ...
- Data size: ... conversations / ... facts
- Before: recall@10 ..., ingest ..., p50 ...
- After: recall@10 ..., ingest ..., p50 ...
- What surprised us: ...
- Quote from the partner (with permission): ...
- Reproduce: link to the raw JSONL in benchmarks/arena/results/

Publish only with the partner's written permission. Do not publish a number you
did not measure.

## Rules

- Never quote a number you did not measure on their data.
- Never say "world's best" or "world number 1".
- Label every claim Measured / Shipped / Thesis.
- If the pilot fails, write it down as a negative result and ship it. That is
  worth more than a win you cannot reproduce.
