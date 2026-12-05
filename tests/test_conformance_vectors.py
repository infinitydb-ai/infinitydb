"""Conformance vectors: the receipt format as data, checked by two implementations.

``conformance/verify.py`` is written from ``docs/RECEIPT-SPEC.md`` and does not
import ``infinitydb``. ``infinitydb.erasure.verify_receipt`` is the producer's
own verifier. If they disagree on any vector, either the spec is ambiguous or one
of them has a bug — both are release blockers, which is why this runs on every
commit rather than at receipt time.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

from infinitydb.erasure import verify_receipt as shipped_verify

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFORMANCE = ROOT / "conformance"
VECTORS = CONFORMANCE / "vectors"


def _load_reference():
    """Import conformance/verify.py by path: it is a script, not part of the package."""
    spec = importlib.util.spec_from_file_location(
        "conformance_verify", CONFORMANCE / "verify.py"
    )
    assert spec and spec.loader, "conformance/verify.py is missing"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REFERENCE = _load_reference()
MANIFEST = json.loads((VECTORS / "manifest.json").read_text(encoding="utf-8"))
CASES = [
    (case, json.loads((VECTORS / case["file"]).read_text(encoding="utf-8")))
    for case in MANIFEST["vectors"]
]
IDS = [case["file"].removesuffix(".json") for case in MANIFEST["vectors"]]


def test_the_vectors_on_disk_are_what_the_generator_produces():
    """A vector edited by hand to make a broken verifier pass fails here."""
    result = subprocess.run(
        [sys.executable, str(CONFORMANCE / "make_vectors.py"), "--check"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_the_reference_verifier_does_not_import_the_package_it_verifies():
    """The whole value of the artefact is that it stands alone."""
    source = (CONFORMANCE / "verify.py").read_text(encoding="utf-8")
    for line in source.splitlines():
        stripped = line.strip()
        assert not stripped.startswith("import infinitydb"), stripped
        assert not stripped.startswith("from infinitydb"), stripped


@pytest.mark.parametrize("case,payload", CASES, ids=IDS)
def test_every_vector_yields_the_documented_verdict(case, payload):
    result = REFERENCE.verify(payload, case["anchor"])

    assert result["verified"] is case["expected"]["verified"], (
        f"{case['file']}: expected verified="
        f"{case['expected']['verified']}, got {result}"
    )
    expected_reason = case["expected"]["reason_contains"]
    if expected_reason:
        assert expected_reason in result["reason"], (
            f"{case['file']}: reason {result['reason']!r} does not mention "
            f"{expected_reason!r}"
        )
    else:
        assert result["reason"] == ""
    assert ("entries" in result) is result["verified"]


def test_the_shipped_verifier_agrees_with_the_reference_on_every_vector():
    disagreements = []
    for case, payload in CASES:
        reference = REFERENCE.verify(payload, case["anchor"])
        produced = shipped_verify(payload, case["anchor"])
        if produced["verified"] is not reference["verified"]:
            disagreements.append(
                f"{case['file']}: reference={reference}, shipped={produced}"
            )
        if reference["verified"] and produced.get("entries") != reference["entries"]:
            disagreements.append(
                f"{case['file']}: entry counts differ "
                f"({produced.get('entries')} vs {reference['entries']})"
            )
    assert not disagreements, "\n".join(disagreements)


def test_the_reference_verifier_runs_from_a_command_line(tmp_path):
    """An auditor has a shell, not a Python session."""
    good = VECTORS / "valid-single.json"
    refused = VECTORS / "unknown-version.json"
    garbage = tmp_path / "not-a-receipt.json"
    garbage.write_text("{\"receipt_version\": ", encoding="utf-8")

    def run(*arguments):
        return subprocess.run(
            [sys.executable, str(CONFORMANCE / "verify.py"), *arguments],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=False,
        )

    accepted = run(str(good))
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert json.loads(accepted.stdout)["verified"] is True

    denied = run(str(refused))
    assert denied.returncode == 1
    assert json.loads(denied.stdout)["verified"] is False

    unusable = run(str(garbage))
    assert unusable.returncode == 2

    anchored = run(
        str(VECTORS / "valid-with-anchor.json"), "--anchor", "2:"
        + json.loads((VECTORS / "valid-with-anchor.json").read_text())["entries"][-1][
            "entry_hash"
        ],
    )
    assert anchored.returncode == 0, anchored.stdout
