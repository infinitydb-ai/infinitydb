"""The second implementation must agree with the first.

The Rust reader is an independent implementation of the v1 format. These tests
run it against the same committed fixture the Python suite reads, so a format
change that one side accepts and the other rejects shows up as a failure here
rather than in a customer's archive in 2031.

The binary is optional: a checkout without a Rust toolchain skips these rather
than failing, which keeps the dependency-free `pytest` run working. CI builds it
(see `.github/workflows/format.yml`).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).parent / "fixtures" / "format" / "v1.sqlite"


def _reader() -> Path | None:
    override = os.environ.get("INFINITYDB_RUST_READER")
    if override:
        path = Path(override)
        return path if path.exists() else None
    for profile in ("release", "debug"):
        candidate = (
            REPO_ROOT / "rust" / "infinitydb-read" / "target" / profile / "infinitydb-read"
        )
        if candidate.exists():
            return candidate
    return None


READER = _reader()
pytestmark = pytest.mark.skipif(READER is None, reason="rust reader not built")


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    assert READER is not None
    return subprocess.run(
        [str(READER), *args], capture_output=True, text=True, check=False
    )


def test_the_rust_reader_opens_the_same_fixture() -> None:
    result = _run(str(FIXTURE), "--facts")
    assert result.returncode == 0, result.stderr
    assert "6 atoms" in result.stdout
    assert "6 checked, 0 failed" in result.stdout

    conn = sqlite3.connect(FIXTURE)
    try:
        expected = {row[0] for row in conn.execute("SELECT fact FROM l1_atoms")}
    finally:
        conn.close()
    for fact in expected:
        assert fact.split("\n")[0] in result.stdout

    # And the Python reader describes the same file the same way.
    from infinitydb import format as format_contract

    info = format_contract.read_format(FIXTURE)
    assert info["format_version"] == 1
    assert "format v1" in result.stdout


def test_the_rust_reader_verifies_a_store_this_package_wrote(tmp_path: Path) -> None:
    from infinitydb import InfinityDB

    db_path = tmp_path / "memory.sqlite"
    db = InfinityDB(str(db_path), writer_id="laptop")
    for i in range(4):
        db.add(f"I live in Bengaluru, note {i}", user_id="ada")
    db.close()

    result = _run(str(db_path))
    assert result.returncode == 0, result.stderr
    assert "4 atoms" in result.stdout
    assert "4 checked, 0 failed" in result.stdout
    assert "writer laptop" in result.stdout


def test_a_tampered_proof_fails_in_the_rust_reader(tmp_path: Path) -> None:
    copy = tmp_path / "tampered.sqlite"
    shutil.copy2(FIXTURE, copy)
    conn = sqlite3.connect(copy)
    conn.execute("UPDATE l6_proof SET hash = 'deadbeef' WHERE rowid = 1")
    conn.commit()
    conn.close()

    result = _run(str(copy))
    assert result.returncode == 4
    assert "1 failed" in result.stdout
    assert "proof failed:" in result.stderr


def test_a_newer_format_is_refused_by_the_rust_reader(tmp_path: Path) -> None:
    copy = tmp_path / "future.sqlite"
    shutil.copy2(FIXTURE, copy)
    conn = sqlite3.connect(copy)
    conn.execute(
        "UPDATE infinitydb_schema_meta SET value = '99' WHERE key = 'format_version'"
    )
    conn.commit()
    conn.close()

    result = _run(str(copy))
    assert result.returncode == 3
    assert "newer than this reader" in result.stderr
