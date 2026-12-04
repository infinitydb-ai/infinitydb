"""`python -m infinitydb.erase_demo` — the erasure claim, executed.

The repository says a deletion survives a backup restore. That sentence is the
whole product argument, and until someone can run it in one command it is a
paragraph, not a property. This script stores facts for two people, backs the
store up the way an operator does, erases one person, restores the backup over
the live files, and shows that the erased person is still gone — then verifies
the receipt in a subprocess where `cryptography` cannot be imported, which is
the part an auditor has to be able to do without you.

    python -m infinitydb.erase_demo
    python -m infinitydb.erase_demo --path /tmp/infinitydb-erase-demo

Needs the `crypto` extra: `pip install "infinitydb-ai[crypto]"`. No network, no
key of yours, no model call.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

# A verifier that is not allowed to import `cryptography`. Poisoning the module
# cache is the only way to prove the claim rather than assert it: if any code
# path reached for the extra, this import would raise.
VERIFIER = textwrap.dedent(
    """
    import json, sys
    sys.modules["cryptography"] = None
    sys.modules["cryptography.hazmat"] = None
    sys.modules["cryptography.hazmat.primitives"] = None
    from infinitydb.erasure import verify_receipt
    print(json.dumps(verify_receipt(json.load(open(sys.argv[1])))))
    """
).strip()

ALICE = ["I live in Berlin.", "My card ends in 4471."]
BOB = ["I live in Oslo."]


def _crypto_available() -> bool:
    try:
        import cryptography  # noqa: F401
    except ImportError:  # pragma: no cover - depends on the install
        return False
    return True


def _step(n: int, title: str) -> None:
    print(f"step {n}  {title}")


def _verify_offline(receipt_path: Path) -> dict:
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = (
        str(root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    )
    proc = subprocess.run(
        [sys.executable, "-c", VERIFIER, str(receipt_path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:  # pragma: no cover - surfaced verbatim if it happens
        print(proc.stdout.rstrip())
        print(proc.stderr.rstrip())
        return {"verified": False, "reason": "the verifier errored"}
    return json.loads(proc.stdout.strip().splitlines()[-1])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Erase a person, restore the backup, prove they are still gone."
    )
    ap.add_argument(
        "--path",
        default=None,
        help="keep the store, backup and receipt in this directory (default: a temp dir, removed)",
    )
    ap.add_argument("--reason", default="dsar-2026-12", help="recorded on the receipt")
    args = ap.parse_args(argv)

    if not _crypto_available():
        print("This demo uses the sealed store, which needs the crypto extra:")
        print('  pip install "infinitydb-ai[crypto]"')
        return 2

    from infinitydb.crypto import SovereignVault
    from infinitydb.erasure import ErasureAttestor, verify_receipt

    work = Path(tempfile.mkdtemp(prefix="infinitydb-erase-")) if args.path is None else Path(args.path)
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "sealed.db"
    keys_path = work / "keys.db"
    ledger_path = work / "erasures.jsonl"
    receipt_path = work / "receipt.json"

    def open_vault() -> SovereignVault:
        return SovereignVault(db_path, keyring_path=keys_path)

    print("InfinityDB — erasure that survives a restore")
    print(f"  files  {work}")
    print()

    vault = open_vault()
    for text in ALICE:
        vault.add(text, "alice")
    for text in BOB:
        vault.add(text, "bob")
    _step(1, f"store  {len(ALICE)} facts for alice, {len(BOB)} for bob")

    shutil.copy2(db_path, work / "sealed.pre-erase.bak")
    shutil.copy2(keys_path, work / "keys.pre-erase.bak")
    _step(2, "back up the whole store — this is what the operator restores later")

    attestor = ErasureAttestor.from_vault(vault, ledger_path)
    receipt = attestor.erase("alice", reason=args.reason)
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _step(
        3,
        f"erase alice  atoms {receipt['atoms']}  readable now {receipt['atoms_readable']}  "
        f"key {receipt['key_fingerprint']}  digest {receipt['digest'][:16]}…",
    )
    alice_after_erase = vault.recall("berlin", "alice")["masked"]
    vault.close()

    shutil.copy2(work / "sealed.pre-erase.bak", db_path)
    shutil.copy2(work / "keys.pre-erase.bak", keys_path)
    restored = open_vault()
    resurrected = restored.recall("berlin", "alice")["results"][0]["readable"] is True
    _step(4, f"restore the backup over the live files  alice readable again: {resurrected}")

    report = ErasureAttestor.from_vault(restored, ledger_path).reconcile()
    alice_masked = restored.recall("berlin", "alice")["masked"]
    bob_readable = restored.recall("oslo", "bob")["results"][0]["readable"] is True
    alice_visible = restored.recall("berlin", "alice")["results"][0]["fact"]
    _step(
        5,
        f"reconcile  revoked {report['revoked_entities']}  re-shredded {report['re_shredded']}"
        f"  alice now: {alice_visible!r}  bob readable: {bob_readable}",
    )
    restored.close()

    offline = _verify_offline(receipt_path)
    _step(
        6,
        "verify the receipt with no keyring and no cryptography  "
        + json.dumps(offline, sort_keys=True),
    )

    ok = (
        alice_after_erase == len(ALICE)
        and resurrected
        and alice_masked == len(ALICE)
        and bob_readable
        and offline.get("verified") is True
        and verify_receipt(receipt)["verified"] is True
    )
    print()
    if ok:
        print("PASS  the deletion outlived the restore, and the receipt checked itself")
        print(f"      receipt {receipt_path}")
        print(f"      ledger  {ledger_path}  (ship this with the backups)")
        if args.path is None:
            shutil.rmtree(work, ignore_errors=True)
        return 0
    print("FAIL  one of the six steps did not hold — see the line above")
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
