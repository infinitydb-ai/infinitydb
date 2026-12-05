#!/usr/bin/env python3
"""Independent verifier for `oams-erasure-receipt/1.0`.

This file deliberately does **not** import ``infinitydb``. The point of a receipt
is that the person checking it does not have to install, build, or trust the
software that produced it — only Python 3.10+ and this file. It is written from
``docs/RECEIPT-SPEC.md`` and nothing else, so when it disagrees with
``infinitydb.erasure.verify_receipt`` the spec is ambiguous and one of the two is
wrong; ``tests/test_conformance_vectors.py`` runs both over every vector in
``conformance/vectors`` and fails on disagreement.

Usage::

    python conformance/verify.py receipt.json
    python conformance/verify.py receipt.json --anchor 12:ab12…      # count:head
    python conformance/verify.py receipt.json --anchor-file anchor.json

Exit codes: ``0`` verified, ``1`` refused, ``2`` the input was not a receipt at
all. Nothing is printed to stdout except JSON, so it can be piped.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

VERSION = "oams-erasure-receipt/1.0"

#: §3.1 — every field, and no others are required.
RECEIPT_FIELDS = (
    "receipt_version",
    "issued_at",
    "tenant_id",
    "user_id",
    "key_fingerprint",
    "revoked_at",
    "ledger_seq",
    "ledger_head",
    "ledger_anchor",
    "key_existed",
    "key_present_now",
    "atoms",
    "atoms_readable",
    "entries",
    "digest",
)

#: §3.2 — the fields of an embedded ledger entry, ``entry_hash`` included.
ENTRY_FIELDS = (
    "seq",
    "prev",
    "ts",
    "tenant_id",
    "user_id",
    "key_fingerprint",
    "reason",
    "entry_hash",
)


def canonical(payload: Any) -> bytes:
    """§2: sorted keys at every level, no whitespace, UTF-8."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def digest(payload: Any) -> str:
    return hashlib.sha256(canonical(payload)).hexdigest()


def _refuse(reason: str) -> dict[str, Any]:
    return {"verified": False, "reason": reason}


def verify(
    receipt: dict[str, Any], anchor: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Run §5 in order and stop at the first failure."""
    if not isinstance(receipt, dict):
        return _refuse("input is not a JSON object")

    # 1. Version. Unknown versions are not best-effort parsed.
    version = receipt.get("receipt_version")
    if version != VERSION:
        return _refuse(f"unknown receipt version {version!r}, expected {VERSION}")

    # 2. Completeness.
    absent = [field for field in RECEIPT_FIELDS if field not in receipt]
    if absent:
        return _refuse(f"receipt is missing required field(s): {', '.join(absent)}")

    # 3. Digest over everything except the digest itself.
    body = {key: value for key, value in receipt.items() if key != "digest"}
    if digest(body) != receipt["digest"]:
        return _refuse("digest does not match the receipt body")

    # 4. At least one ledger entry.
    entries = receipt["entries"]
    if not isinstance(entries, list) or not entries:
        return _refuse("entries is empty: a receipt must carry at least one ledger entry")

    tenant_id = receipt["tenant_id"]
    user_id = receipt["user_id"]
    previous_seq = 0
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return _refuse(f"entries[{index}] is not an object")

        # 7 (fields first, so a missing one is named rather than inferred).
        absent = [field for field in ENTRY_FIELDS if field not in entry]
        if absent:
            return _refuse(
                f"entries[{index}] is missing required field(s): {', '.join(absent)}"
            )

        # 5. Entity binding.
        if entry["tenant_id"] != tenant_id or entry["user_id"] != user_id:
            return _refuse(
                f"entries[{index}] belongs to another entity: the receipt mixes entities"
            )

        # 6. Sequence strictly increasing from 1.
        seq = entry["seq"]
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= previous_seq:
            return _refuse(
                f"entries[{index}] has seq {seq!r}: the ledger sequence is not increasing"
            )
        previous_seq = seq

        # 7. Entry integrity.
        entry_body = {key: value for key, value in entry.items() if key != "entry_hash"}
        if digest(entry_body) != entry["entry_hash"]:
            return _refuse(f"entries[{index}] (seq {seq}) has been modified")

    # 8. Head.
    if entries[-1]["entry_hash"] != receipt["ledger_head"]:
        return _refuse("ledger_head does not match the last entry's hash")

    # 9. The key is gone.
    if receipt["key_present_now"]:
        return _refuse("key_present_now is true: the entity's key still exists")

    # 10. Nothing decrypts.
    if receipt["atoms_readable"]:
        return _refuse(
            f"atoms_readable is {receipt['atoms_readable']!r}: sealed atoms are still readable"
        )

    # 11. Optional anchor published when the erasure happened.
    if anchor:
        try:
            wanted = int(anchor.get("count", 0))
        except (TypeError, ValueError):
            return _refuse("anchor count is not an integer")
        head = str(anchor.get("head", ""))
        recorded = receipt["ledger_anchor"]
        if not isinstance(recorded, dict):
            return _refuse("ledger_anchor is not an object")
        carried = int(recorded.get("count", 0) or 0)
        if wanted > carried:
            return _refuse(
                f"the anchor is newer than the receipt (anchor {wanted} entries, "
                f"receipt recorded {carried}): the receipt predates the anchor"
            )
        if wanted and entries[0]["seq"] > wanted:
            return _refuse(
                "the anchored entry is missing: the receipt starts after it"
            )
        for entry in entries:
            if entry["seq"] == wanted:
                if entry["entry_hash"] != head:
                    return _refuse(
                        "the ledger was rewritten before its head was published: "
                        f"seq {wanted} hashes differently"
                    )
                break
        else:
            return _refuse(f"the anchored entry (seq {wanted}) is not in the receipt")

    return {"verified": True, "reason": "", "entries": len(entries)}


def _parse_anchor(text: str) -> dict[str, Any]:
    count, _, head = text.partition(":")
    if not _ and not head:
        raise ValueError("anchor must look like COUNT:HEAD")
    return {"count": int(count), "head": head.strip()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="verify-receipt",
        description="Verify an oams-erasure-receipt/1.0 with no dependency on its producer.",
    )
    parser.add_argument("receipt", help="receipt JSON file")
    parser.add_argument(
        "--anchor",
        default="",
        help="the anchor you published at erasure time, as COUNT:HEAD",
    )
    parser.add_argument(
        "--anchor-file", default="", help="a JSON file holding {count, head}"
    )
    args = parser.parse_args(argv)

    try:
        receipt = json.loads(Path(args.receipt).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"verified": False, "reason": f"unreadable receipt: {exc}"}))
        return 2

    anchor: dict[str, Any] | None = None
    try:
        if args.anchor:
            anchor = _parse_anchor(args.anchor)
        elif args.anchor_file:
            anchor = json.loads(Path(args.anchor_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"verified": False, "reason": f"unreadable anchor: {exc}"}))
        return 2

    result = verify(receipt, anchor)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
