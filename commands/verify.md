---
description: Prove InfinityDB's deletion receipt survives a backup restore, in one command
---

Run the erasure demo and report what it printed, in order. Do not summarize it
into a claim before you have the output.

```bash
uvx --from infinitydb-ai infinitydb-erase-demo
```

If `uvx` is not installed:

```bash
pip install "infinitydb-ai[crypto]"
python -m infinitydb.erase_demo
```

What the six lines mean, so you can tell the user what they just watched:

1. two people's facts are stored in one sealed SQLite file; the keys live in a separate keyring
2. the whole store is backed up, the way an operator would before an incident
3. one person is erased: their key is deleted, the ciphertext stays, the receipt names the key by fingerprint only
4. the backup is restored over the live files — and that person is readable again, which is what happens to every store that deletes without a ledger
5. `reconcile()` re-shreds them before reads are served; the other person is untouched
6. the receipt is verified in a subprocess where `cryptography` cannot be imported

Report the receipt's digest and the PASS/FAIL line verbatim. If the command
fails, report the exit code and the last line of output; do not claim the
deletion property holds on a machine where the demo did not reach PASS.
