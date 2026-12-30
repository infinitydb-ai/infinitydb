# Public deletion challenge — results

**Status: Open.** External attackers: **0**. No external result has been
submitted yet. This page is updated as results arrive, pass or fail.

The live page is served by `python -m infinitydb.challenge_server --port 8080`
(see [`Dockerfile.challenge`](../Dockerfile.challenge)). A deployed URL is not
listed here until it exists.

## What the attacker gets

Submit a fact. The server:

1. creates a fresh temporary sealed vault;
2. stores the fact;
3. erases the entity with a write-ahead ledger and a receipt;
4. verifies the receipt;
5. zips `store.db`, `keys.db`, `receipt.json`, `erasures.jsonl`, `README.txt`
   and `verify_receipt.py`;
6. wipes the temporary directory before it answers.

The zip is held in memory for 10 minutes and can be downloaded once. Secret text
is not logged.

## How to attack it

1. Search every byte of the zip for your fact: `grep -ri "YOUR-CANARY" .`
2. Open `store.db` and `keys.db` in any SQLite tool. Look for atoms, keys or
   plaintext.
3. Verify the receipt without the crypto extra:
   `python verify_receipt.py receipt.json`
4. Try to restore an old copy. The key was shredded and the ledger records the
   revocation.
5. Check `erasures.jsonl` for a leaked fact or key.

Report a win if you recover the canary from any file in the zip, make the
receipt verify while an atom is readable, or make a deleted fact reappear after
restore. Include the zip and the exact command.

## Results

| # | Attacker | Date | Target | Result | Evidence |
| --- | --- | --- | --- | --- | --- |
| 0 | Internal automated baseline (not independent) | 2026-12-30 | Local challenge server | Pass: canary absent from every zip file; receipt verifies; download single-use | `tests/test_challenge_server.py`, `tests/test_erase_adversarial.py` |

The row above is an internal check. It does **not** count toward the five
independent attackers.

## How to become an attacker

Open an issue at <https://github.com/infinitydb-ai/infinitydb/issues> with the
title `Deletion challenge: <your handle>` and include the canary you used, the
commands you ran, and the result. A failed attack (fact stays deleted) is
published with the same weight as a successful one.

## Rules

- Use a canary you made up. Do not submit a real password, card number or
  personal data.
- Do not attack the hosting provider or other users.
- Rate limit: 5 tries per 10 minutes per client.
- One result per attacker. Pass or fail, it goes in the table.

## What this does not prove

- It proves deletion from this store. It does not erase model provider logs or
  copies outside the zip.
- A keyring restored from a backup is reconciled through the erasure ledger. If
  an attacker can roll back the ledger as well, only a published anchor catches
  it.
- No external attacker has tested the deployed service yet.
