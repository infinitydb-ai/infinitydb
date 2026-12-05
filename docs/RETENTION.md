# Retention: forgetting you can review, approve and check

Every memory product eventually grows a delete button. This one does not, on
purpose. A retention run here is a **decision**, and the decision is an artefact
you can read before it acts, bind an approval to, and verify afterwards.

```bash
pip install infinitydb-ai

# 1. Look at what a policy would do. Writes nothing.
infinitydb retain policy.json --db memory.db

# 2. Approve exactly that, or it refuses.
infinitydb retain policy.json --db memory.db --apply --expect-plan <hash>

# 3. Check the record later, from any copy of the file.
infinitydb retain policy.json --db memory.db --verify
```

`policy.json`:

```json
{"rules": [
  {"name": "clinical-30d",  "category": "health",   "older_than_days": 30},
  {"name": "inferred-90d",  "epistemic": "inferred", "older_than_days": 90},
  {"name": "keep-verified", "action": "keep", "epistemic": "verified"}
]}
```

## The four guarantees, and what each one actually buys

**1. Nothing is deleted without a plan you could read first.** `retain()` is a
dry run unless you pass `dry_run=False`. The dry run computes the same
selections, the same counts and the same `plan_hash` that an apply would use, and
returns `skipped` broken down by reason (`verified`, `superseded (would destroy
as_of history)`) rather than silently returning a smaller number.

**2. The plan you approved is the plan that ran.** The plan hash covers the
policy digest, the tenant scope and the sorted `(rule, atom_id)` pairs — and
deliberately not the wall clock. `--expect-plan <hash>` makes the apply fail
before writing anything if the selections changed in between (a new atom that
aged over the threshold, an edited rule, a different `--user`). No partial
delete, no "close enough".

**3. What was deleted is recorded without being reproduced.** One journal row
per purged atom in `l5_retention_log`: the rule that fired, the atom's category
and epistemic status, its SHA-256, the plan hash, the policy digest, and when.
Never the fact. A journal that kept the text would defeat the purge it is
supposed to evidence.

**4. The record cannot be quietly rewritten.** Rows are hash-chained:
`entry_hash` covers the row body plus `prev_hash`. `verify_retention_journal()`
re-walks the chain, recomputes every link and names the first line that fails —
`entry 7 was modified`, or `entry 9 does not follow the previous entry`. The head
hash is what you publish outside the file, which is the only way to catch a
truncated chain (see the limitation below).

## The two guards

Both are refusals, not warnings, and both are strings in the report rather than
silence:

| Guard | Why |
|---|---|
| `verified` atoms are skipped | `epistemic = 'verified'` is the engine's own record that an outcome confirmed the fact. Age alone is not evidence that a confirmed fact became worthless. Opt in with `include_verified: true`. |
| atoms on either side of a `supersedes` edge are skipped | deleting the old side destroys `recall(as_of=...)`, the one property that makes "what did we believe on that date" answerable. Opt in with `include_superseded: true`. |

A `keep` rule beats every later rule, so "forget everything older than 90 days,
except health data and anything verified" is expressible without arithmetic.

## Worked example

```
$ infinitydb retain policy.json --db memory.db
retention: 3 rule(s), dry run, 1,204 atom(s) scanned
  purge  clinical-30d               0 atom(s)
  purge  inferred-90d             181 atom(s)
  keep   keep-verified              0 atom(s)
selected 181, protected 12, purged 0
  skipped 9: verified
  skipped 4: superseded (would destroy as_of history)
policy 481539f8…135a3
plan   55cb4d1c…21482
nothing was written. approve this exact plan with:
  --apply --expect-plan 55cb4d1c…21482
```

```
$ infinitydb retain policy.json --db memory.db --apply --expect-plan 55cb4d1c…21482
…
journalled in l5_retention_log. this is a row delete, not crypto-shredding:
an older backup still contains the rows.
```

```
$ infinitydb retain policy.json --db memory.db --verify
journal: 181 entr(y/ies), chain verified, 181 in scope
head   99344008…042da
1 plan(s), 1 policy digest(s) recorded
```

## What this is not

Stated here because the alternative is a buyer discovering it later:

- **Not crypto-shredding.** A purge deletes rows. Restore last night's backup of
  the file and the atoms are back. For the property that survives a restore, erase
  the subject through `ErasureAttestor` so the key is revoked and the hash-chained
  ledger can reconcile after the restore — see [ERASURE.md](ERASURE.md).
- **Not complete tamper-proofing.** The chain detects an edited, inserted or
  removed *middle* line. Deleting the last lines shortens the chain and still
  verifies, because nothing inside a file can know how long it was meant to be.
  Publishing `head` somewhere the backups cannot reach — a ticket, a log, another
  system — is what closes that. The same reasoning as the erasure ledger's
  `anchor.json`.
- **Not a legal record.** It is evidence a competent engineer assembled. Whether
  it discharges an obligation is your counsel's call.
- **Not a benchmark.** No comparison to any other product's retention feature is
  asserted here, because none was run. The claims above are structural: the hash
  chain either verifies or it does not.
- **Not on Postgres yet.** `retain()` and the journal are SQLite-only; the
  Postgres engine store raises `NotImplementedError` rather than pretending.

## Why this shape, if you are comparing products

A TTL delete is a rule in a scheduler and a `DELETE` in a loop; that is a week of
work anywhere. The expensive part is what surrounds it: a plan whose hash can be
approved, a refusal to run a plan that changed, a journal that proves which rule
fired without retaining the content, a chain that names the line that was edited,
and guards that refuse the two deletions which would break promises the engine
already makes. Those are the parts that show up in an audit and that a competitor
cannot bolt on later without redesigning their delete path.
