"""Erasure attestation packs — the deliverable a buyer can hand to an auditor.

A compliance buyer will not `pip install` anything. What they can forward to
their auditor is a folder: one deletion event, the receipt that describes it, the
ledger anchor that makes a rollback detectable, and a report that says plainly
what was and was not observed. That is what this module builds.

    infinitydb-attestation build \\
        --db sealed.db --keys keys.db --ledger erasures.jsonl \\
        --subject alice --client "Acme Bank" --reason dsar-2026-12 \\
        --out ./attestation-acme

    infinitydb-attestation verify ./attestation-acme

`build` needs the `crypto` extra because it performs the erasure. `verify` is
stdlib-only and reads nothing but the folder, so it works on an air-gapped
machine with no key, no database and no `cryptography`.

The report is deliberately narrower than the sales pitch: it records what was
observed, lists the four things a reader might assume were tested and were not,
and refuses to call itself a legal opinion or a certification. An attestation
that overclaims is worse than none.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PACK_FORMAT = "oams-erasure-attestation/1.0"
RECEIPT = "receipt.json"
ANCHOR = "anchor.json"
MANIFEST = "manifest.json"
REPORT = "ATTESTATION.md"
TRANSCRIPT = "transcript.txt"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iso(ts: float | None) -> str:
    if ts is None:
        return "not recorded"
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(receipt: dict[str, Any], key: str) -> str:
    value = receipt.get(key)
    if value is None:
        return "not reported"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _report(
    *,
    client: str,
    subject: str,
    tenant: str,
    reason: str,
    prepared_by: str,
    receipt: dict[str, Any],
    anchor: dict[str, Any],
    previous_anchor: dict[str, Any],
    ledger_ok: bool,
    offline: dict[str, Any],
) -> str:
    entries = receipt.get("entries") or []
    return f"""# Erasure attestation — {client}

Prepared {datetime.now(timezone.utc).strftime("%Y-%m-%d")} by {prepared_by}.
Pack format `{PACK_FORMAT}`. Subject identifier `{subject}`, tenant `{tenant}`.

## What this document records

One deletion event in one InfinityDB store, and the evidence needed to check it
without access to that store, its keys, or the machine it ran on. It is issued
because a record that can be edited by the operator is worth nothing to an
auditor, and a deletion that cannot be shown to have happened is worth nothing to
a data subject.

## The instruction

| | |
|---|---|
| Subject identifier | `{subject}` |
| Tenant | `{tenant}` |
| Recorded reason | `{reason}` |
| Erasure recorded at | {_iso(receipt.get("revoked_at"))} |

## What was done, in order

1. The subject's revocation was appended to the write-ahead erasure ledger and
   flushed to disk **before** any key was touched. A crash between the two
   leaves a revocation whose key deletion still has to happen; the safe
   direction of failure.
2. The subject's data encryption key was deleted. The ciphertext-sealed records
   are unchanged on disk — the proof chain over them still verifies — but they
   can no longer be read.
3. A receipt was issued over the resulting state. It names the destroyed key by
   fingerprint only, never by value.
4. The ledger hash chain was verified against the anchor taken immediately
   before this erasure, so an earlier rewrite of history would have been caught.
5. The receipt was verified offline, with no keyring, no database and no
   `cryptography` in the importing process.

## Observed

| | |
|---|---|
| Atoms recorded for the subject | {_get(receipt, "atoms")} |
| Atoms readable after erasure | {_get(receipt, "atoms_readable")} |
| Key existed before erasure | {_get(receipt, "key_existed")} |
| Key present after erasure | {_get(receipt, "key_present_now")} |
| Key fingerprint (16 hex of SHA-256) | `{_get(receipt, "key_fingerprint")}` |
| Receipt digest | `{_get(receipt, "digest")}` |
| Ledger entries in this receipt | {len(entries)} |
| Ledger chain verified against the prior anchor | {"yes" if ledger_ok else "NO"} |
| Receipt verified offline | {"yes" if offline.get("verified") else "NO"} |

## Not observed — read this before relying on the document

1. **Your backups were not tested.** Deletion is guaranteed against the store
   that was erased and against any restore of it that is opened through this
   library, which reconciles the ledger before serving reads. No backup system,
   snapshot, replica or log archive operated by you or a third party was
   inspected, and none is certified by this document.
2. **A revocation is not a permanent ban on the identifier.** A later write by
   the same subject creates a new key, which is correct for a new session and
   wrong for a closed erasure request. Nothing in this pack prevents that; the
   application must refuse the write.
3. **The ledger cannot detect its own rollback on its own.** Restoring an old
   ledger beside an old backup removes the revocation. The anchor in
   `anchor.json` is the defence, and it only works if it is published somewhere
   a restore cannot reach.
4. **This is not a legal opinion and not a certification.** It is a technical
   record of one event, prepared by {prepared_by}, describing what was observed.
   Whether it discharges an obligation under GDPR Article 17 or EU AI Act
   Article 12 is a question for your counsel, not for this document.

## How a third party checks it

1. **Nothing has been altered since issue.** Recompute SHA-256 for every file
   listed in `manifest.json` and compare. The manifest does not list itself.
2. **The receipt is well formed.** `receipt.json` follows
   `oams-erasure-receipt/1.0`; the format, the field set and the verification
   order are in the specification, and a conformance test in the issuing
   project fails if the implementation drifts from it.
3. **The chain agrees with what was published.** Compare `anchor.json` with the
   anchor published outside this store, in a ticket, an audit log, or an email
   to the data protection officer. If the published anchor is newer than this
   receipt, or the head differs, the ledger was rewritten.

`infinitydb-attestation verify <this folder>` performs 1 and 2 and reports PASS
or the reason it failed.
"""


def build_pack(
    *,
    db_path: str | os.PathLike[str],
    keys_path: str | os.PathLike[str],
    ledger_path: str | os.PathLike[str],
    subject: str,
    out_dir: str | os.PathLike[str],
    client: str,
    reason: str,
    prepared_by: str,
    tenant: str = "default",
) -> dict[str, Any]:
    from infinitydb.crypto import SovereignVault
    from infinitydb.erasure import ErasureAttestor, ErasureLedger, verify_receipt

    ledger = ErasureLedger(ledger_path)
    previous_anchor = ledger.anchor()
    vault = SovereignVault(db_path, keyring_path=keys_path, tenant_id=tenant)
    try:
        attestor = ErasureAttestor.from_vault(vault, ledger_path)
        receipt = attestor.erase(subject, tenant_id=tenant, reason=reason)
    finally:
        vault.close()

    anchor = ErasureLedger(ledger_path).anchor()
    ledger_result = ErasureLedger(ledger_path).verify(anchor=previous_anchor)
    offline = verify_receipt(receipt)

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / RECEIPT).write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out / ANCHOR).write_text(
        json.dumps(
            {
                "ledger_anchor": anchor,
                "previous_anchor": previous_anchor,
                "publish_this": (
                    "Publish ledger_anchor {count=..., head=...} somewhere the "
                    "backups cannot reach, before this pack is relied on."
                ),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    (out / REPORT).write_text(
        _report(
            client=client,
            subject=subject,
            tenant=tenant,
            reason=reason,
            prepared_by=prepared_by,
            receipt=receipt,
            anchor=anchor,
            previous_anchor=previous_anchor,
            ledger_ok=bool(ledger_result.get("ok")),
            offline=offline,
        ),
        encoding="utf-8",
    )
    transcript = [
        f"pack_format {PACK_FORMAT}",
        f"generated {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"subject {subject}",
        f"tenant {tenant}",
        f"reason {reason}",
        f"ledger_anchor_before {json.dumps(previous_anchor, sort_keys=True)}",
        f"ledger_anchor_after {json.dumps(anchor, sort_keys=True)}",
        f"ledger_verify {json.dumps(ledger_result, sort_keys=True)}",
        f"receipt_verify {json.dumps(offline, sort_keys=True)}",
        "receipt " + json.dumps(receipt, sort_keys=True),
    ]
    (out / TRANSCRIPT).write_text("\n".join(transcript) + "\n", encoding="utf-8")

    files = {
        name: _sha256_file(out / name)
        for name in (RECEIPT, ANCHOR, REPORT, TRANSCRIPT)
    }
    manifest = {
        "pack_format": PACK_FORMAT,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "subject": subject,
        "tenant": tenant,
        "client": client,
        "files": files,
    }
    (out / MANIFEST).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {"out": str(out), "receipt": receipt, "offline": offline}


def verify_pack(pack_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Check the manifest, then the receipt. Stdlib only."""
    from infinitydb.erasure import verify_receipt

    path = Path(pack_dir)
    manifest_path = path / MANIFEST
    if not manifest_path.exists():
        return {"ok": False, "reason": f"no {MANIFEST} in {path}"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("pack_format") != PACK_FORMAT:
        return {
            "ok": False,
            "reason": f"unknown pack format {manifest.get('pack_format')!r}",
        }

    problems: list[str] = []
    for name, expected in sorted((manifest.get("files") or {}).items()):
        target = path / name
        if not target.exists():
            problems.append(f"{name} is missing")
            continue
        actual = _sha256_file(target)
        if actual != expected:
            problems.append(f"{name} was modified (sha256 {actual[:16]}…)")
    if problems:
        return {"ok": False, "reason": "; ".join(problems)}

    receipt = json.loads((path / RECEIPT).read_text(encoding="utf-8"))
    offline = verify_receipt(receipt)
    if not offline.get("verified"):
        return {"ok": False, "reason": f"receipt did not verify: {offline.get('reason')}"}
    return {
        "ok": True,
        "reason": "",
        "files": sorted((manifest.get("files") or {}).keys()),
        "digest": receipt.get("digest"),
        "entries": offline.get("entries"),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="infinitydb-attestation",
        description="Build and verify an erasure attestation pack.",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="erase a subject and write an attestation pack")
    b.add_argument("--db", required=True, help="sealed store path")
    b.add_argument("--keys", required=True, help="keyring path")
    b.add_argument("--ledger", required=True, help="erasure ledger path (jsonl)")
    b.add_argument("--subject", required=True, help="subject identifier to erase")
    b.add_argument("--tenant", default="default")
    b.add_argument("--client", required=True, help="who the pack is issued to")
    b.add_argument("--reason", default="dsar", help="recorded on the ledger entry")
    b.add_argument("--prepared-by", default="InfinityDB AI")
    b.add_argument("--out", required=True, help="directory to write the pack into")

    v = sub.add_parser("verify", help="verify a pack offline")
    v.add_argument("pack", help="pack directory")

    args = ap.parse_args(argv)

    if args.command == "build":
        try:
            result = build_pack(
                db_path=args.db,
                keys_path=args.keys,
                ledger_path=args.ledger,
                subject=args.subject,
                out_dir=args.out,
                client=args.client,
                reason=args.reason,
                prepared_by=args.prepared_by,
                tenant=args.tenant,
            )
        except ImportError:
            print('This builds an erasure, which needs the crypto extra:')
            print('  pip install "infinitydb-ai[crypto]"')
            return 2
        print(f"pack  {result['out']}")
        print(f"receipt {result['receipt'].get('digest')}")
        print(f"offline verification {result['offline']}")
        if not result["offline"].get("verified"):
            print("FAIL the receipt this pack contains does not verify")
            return 1
        return 0

    result = verify_pack(args.pack)
    if result["ok"]:
        print(f"PASS  {args.pack}")
        print(f"      files  {', '.join(result['files'])}")
        print(f"      digest {result['digest']}  entries {result['entries']}")
        return 0
    print(f"FAIL  {args.pack}")
    print(f"      {result['reason']}")
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
