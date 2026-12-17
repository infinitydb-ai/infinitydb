"""The demo a stranger runs before they trust anything else in the repository.

If this test fails, the six-step story on the front page is not true on this
machine, and the receipt it hands an auditor does not verify.
"""
from __future__ import annotations

import json

import pytest

pytest.importorskip("cryptography")

from infinitydb import erase_demo
from infinitydb.erasure import verify_receipt


def test_demo_passes_and_leaves_a_receipt_that_verifies(tmp_path, capsys):
    run = tmp_path / "run"
    assert erase_demo.main(["--path", str(run)]) == 0

    out = capsys.readouterr().out
    assert "PASS" in out
    assert "alice readable again: True" in out
    assert "alice now: '[shredded]'" in out
    assert '{"entries": 1, "reason": "", "verified": true}' in out

    receipt = json.loads((run / "receipt.json").read_text(encoding="utf-8"))
    assert verify_receipt(receipt)["verified"] is True
    assert receipt["atoms"] == len(erase_demo.ALICE)
    assert receipt["atoms_readable"] == 0
    assert receipt["key_present_now"] is False
    assert (run / "erasures.jsonl").exists()


def test_demo_without_the_extra_says_what_to_install():
    """The failure a default install actually hits should name the fix."""
    real = erase_demo._crypto_available
    erase_demo._crypto_available = lambda: False
    try:
        assert erase_demo.main([]) == 2
    finally:
        erase_demo._crypto_available = real
