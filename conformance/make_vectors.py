#!/usr/bin/env python3
"""Generate the receipt conformance vectors in ``conformance/vectors``.

The vectors are receipts, not test fixtures in Python: a third party can hand one
to their own verifier without reading a line of this repository. They are
generated rather than typed so the hashes are right, and ``--check`` fails when
the files on disk are not what this script produces — so a vector cannot be
quietly edited to make a broken implementation pass.

No crypto and no ``infinitydb`` import: a receipt is JSON plus hashes, and the
cases below are the ways one can be wrong.

    python conformance/make_vectors.py           # rewrite the files
    python conformance/make_vectors.py --check   # fail if they drifted
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
VECTORS = HERE / "vectors"
SPEC = "docs/RECEIPT-SPEC.md"
VERSION = "oams-erasure-receipt/1.0"
TENANT = "acme"
USER = "alice"
FINGERPRINT = "ab12cd34ef567890"


def canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha(payload: Any) -> str:
    return hashlib.sha256(canonical(payload)).hexdigest()


def chain(reasons: list[str], tenant: str = TENANT, user: str = USER) -> list[dict]:
    """Build a linked ledger: each entry commits to the one before it."""
    entries: list[dict] = []
    prev = ""
    for index, reason in enumerate(reasons, 1):
        entry = {
            "seq": index,
            "prev": prev,
            "ts": 1_700_000_000.0 + index * 3600,
            "tenant_id": tenant,
            "user_id": user,
            "key_fingerprint": FINGERPRINT,
            "reason": reason,
        }
        entry["entry_hash"] = sha(entry)
        prev = entry["entry_hash"]
        entries.append(entry)
    return entries


def rechain(entries: list[dict]) -> list[dict]:
    """Recompute every hash after an edit, the way a competent forger would."""
    prev = ""
    for index, entry in enumerate(entries, 1):
        entry["seq"] = index
        entry["prev"] = prev
        entry.pop("entry_hash", None)
        entry["entry_hash"] = sha(entry)
        prev = entry["entry_hash"]
    return entries


def receipt(entries: list[dict], **overrides: Any) -> dict:
    payload: dict[str, Any] = {
        "receipt_version": VERSION,
        "issued_at": 1_700_000_000.0,
        "tenant_id": TENANT,
        "user_id": USER,
        "key_fingerprint": FINGERPRINT,
        "revoked_at": entries[-1]["ts"],
        "ledger_seq": entries[-1]["seq"],
        "ledger_head": entries[-1]["entry_hash"],
        "ledger_anchor": {"count": entries[-1]["seq"], "head": entries[-1]["entry_hash"]},
        "key_existed": True,
        "key_present_now": False,
        "atoms": 4,
        "atoms_readable": 0,
        "entries": entries,
    }
    payload.update(overrides)
    payload["digest"] = sha(payload)
    return payload


def resign(payload: dict) -> dict:
    """What a forger does: change the body and recompute the digest."""
    body = {key: value for key, value in payload.items() if key != "digest"}
    body["digest"] = sha(body)
    return body


def build() -> list[dict]:
    """Every vector, in the order they appear in the manifest."""
    cases: list[dict] = []

    def add(name: str, payload: Any, note: str, expected: dict, anchor=None) -> None:
        cases.append(
            {
                "file": f"{name}.json",
                "note": note,
                "anchor": anchor,
                "expected": expected,
                "payload": payload,
            }
        )

    ok = {"verified": True, "reason_contains": ""}

    single = chain(["dsar"])
    add("valid-single", receipt(single), "One erasure, no anchor supplied.", ok)

    multi = chain(["dsar", "dsar-followup", "user-request"])
    add(
        "valid-multi-entry",
        receipt(multi),
        "Three entries for one entity, ascending seq, unanchored.",
        ok,
    )

    anchored = chain(["dsar", "dsar-followup"])
    add(
        "valid-with-anchor",
        receipt(anchored),
        "The same receipt checked against the anchor published at erasure time.",
        ok,
        anchor={"count": 2, "head": anchored[1]["entry_hash"]},
    )

    renamed = receipt(single)
    renamed["head"] = renamed.pop("ledger_head")
    add(
        "renamed-field",
        resign(renamed),
        "ledger_head renamed to head, digest recomputed: the classic silent break.",
        {"verified": False, "reason_contains": "ledger_head"},
    )

    dropped = receipt(single)
    dropped.pop("ledger_anchor")
    add(
        "dropped-field",
        resign(dropped),
        "anchor removed and the digest recomputed: must be refused by name.",
        {"verified": False, "reason_contains": "ledger_anchor"},
    )

    add(
        "unknown-version",
        resign({**receipt(single), "receipt_version": "oams-erasure-receipt/2.0"}),
        "A future version with a valid digest is an unknown format, not a best effort.",
        {"verified": False, "reason_contains": "version"},
    )

    tampered = receipt(single)
    tampered["digest"] = "0" * 64
    add(
        "digest-mismatch",
        tampered,
        "The body was edited and the digest left alone.",
        {"verified": False, "reason_contains": "digest"},
    )

    add(
        "empty-entries",
        resign({**receipt(single), "entries": []}),
        "A receipt that carries no ledger entry proves nothing.",
        {"verified": False, "reason_contains": "entries"},
    )

    mixed = rechain([dict(entry) for entry in chain(["dsar", "dsar-followup"])])
    mixed[1]["user_id"] = "bob"
    mixed = rechain(mixed)
    add(
        "mixed-entities",
        resign(receipt(mixed)),
        "One entry belongs to another user with the whole chain rehashed: only the entity check can catch it.",
        {"verified": False, "reason_contains": "entities"},
    )

    sequenced = rechain([dict(entry) for entry in chain(["dsar", "dsar-followup"])])
    sequenced[1]["seq"] = 1
    add(
        "seq-not-increasing",
        resign(receipt(sequenced)),
        "Two entries claim seq 1.",
        {"verified": False, "reason_contains": "increasing"},
    )

    edited = chain(["dsar", "dsar-followup"])
    edited[0]["reason"] = "convenience"
    forged = receipt(edited)  # digest is valid over the edited entries
    add(
        "entry-edited",
        forged,
        "An entry body was rewritten without rehashing it; the receipt digest still agrees.",
        {"verified": False, "reason_contains": "modified"},
    )

    head = chain(["dsar", "dsar-followup", "user-request"])
    add(
        "head-mismatch",
        resign(receipt([dict(entry) for entry in head], ledger_head=head[0]["entry_hash"])),
        "ledger_head names entry 1 while the receipt ends at entry 3.",
        {"verified": False, "reason_contains": "head"},
    )

    add(
        "key-present",
        resign({**receipt(single), "key_present_now": True}),
        "The receipt admits the key is still there.",
        {"verified": False, "reason_contains": "key_present_now"},
    )

    add(
        "atoms-readable",
        resign({**receipt(single), "atoms_readable": 2}),
        "Two sealed atoms still decrypted at issue time.",
        {"verified": False, "reason_contains": "readable"},
    )

    add(
        "anchor-newer",
        receipt(single),
        "The verifier holds an anchor with more entries than the receipt recorded: rollback.",
        {"verified": False, "reason_contains": "newer"},
        anchor={"count": 9, "head": "f" * 64},
    )

    before = chain(["dsar", "dsar-followup", "user-request"])
    old_anchor = {"count": 3, "head": before[2]["entry_hash"]}
    rewritten = [dict(entry) for entry in before]
    rewritten[1]["reason"] = "cleared"
    rewritten = rechain(rewritten)
    add(
        "anchor-rewritten",
        receipt(rewritten),
        "The ledger was rewritten consistently before the receipt; only the published anchor catches it.",
        {"verified": False, "reason_contains": "rewritten"},
        anchor=old_anchor,
    )

    full = chain(["dsar-followup", "user-request", "third"])
    add(
        "anchor-entry-missing",
        receipt(full[1:]),
        "The receipt starts at seq 2, so the anchored seq 1 is not inside it.",
        {"verified": False, "reason_contains": "missing"},
        anchor={"count": 1, "head": full[0]["entry_hash"]},
    )

    return cases


def render(payload: Any) -> str:
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail instead of writing")
    args = parser.parse_args(argv)

    cases = build()
    manifest = {
        "spec": SPEC,
        "version": 1,
        "generated_by": "conformance/make_vectors.py",
        "vectors": [
            {
                "file": case["file"],
                "note": case["note"],
                "anchor": case["anchor"],
                "expected": case["expected"],
            }
            for case in cases
        ],
    }

    files = {case["file"]: render(case["payload"]) for case in cases}
    files["manifest.json"] = render(manifest)

    if args.check:
        drifted = []
        for name, text in files.items():
            path = VECTORS / name
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                drifted.append(name)
        extra = sorted(
            path.name
            for path in VECTORS.glob("*.json")
            if path.name not in files
        ) if VECTORS.exists() else []
        if drifted or extra:
            print(
                "vectors have drifted from make_vectors.py: "
                + ", ".join(drifted + [f"{name} (unexpected)" for name in extra]),
                file=sys.stderr,
            )
            return 1
        print(f"vectors ok: {len(cases)} cases, no drift")
        return 0

    VECTORS.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (VECTORS / name).write_text(text, encoding="utf-8")
    print(f"wrote {len(cases)} vectors + manifest to {VECTORS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
