"""The ten-year promise, as a test: a v1 file opens on every future release.

``tests/fixtures/format/v1.sqlite`` was written by the release that introduced
:mod:`infinitydb.format` and is committed. Nothing in this file regenerates it.
If a later release can no longer read it, the promise is broken and the suite
says so, which is the only mechanism that keeps "your memory is readable in
2036" from becoming a line in a README.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from infinitydb import format as format_contract
from infinitydb.core.engine import InfinityDB

FIXTURE = Path(__file__).parent / "fixtures" / "format" / "v1.sqlite"
V1_ATOMS = 6


@pytest.fixture()
def copy_of_fixture(tmp_path: Path) -> Path:
    target = tmp_path / "v1.sqlite"
    shutil.copy2(FIXTURE, target)
    return target


def test_the_committed_fixture_is_v1(tmp_path: Path) -> None:
    info = format_contract.read_format(FIXTURE)
    assert info["format_version"] == 1
    assert info["legacy"] is False
    assert info["tables"] > 20


def test_v1_fixture_still_opens_and_answers(copy_of_fixture: Path) -> None:
    engine = InfinityDB(str(copy_of_fixture))
    try:
        payload = engine.recall("where does Ada live", user_id="ada", n=3)
        facts = [row["fact"] for row in payload["results"]]
        assert any("Bengaluru" in fact or "Lisbon" in fact for fact in facts), facts
        assert engine.stats()["l1_atom_facts"] == V1_ATOMS
        assert engine.stats()["format_version"] == format_contract.FORMAT_VERSION
    finally:
        engine.close()


def test_opening_a_fixture_does_not_move_its_creation_stamp(
    copy_of_fixture: Path,
) -> None:
    before = format_contract.read_format(copy_of_fixture)
    engine = InfinityDB(str(copy_of_fixture))
    engine.close()
    after = format_contract.read_format(copy_of_fixture)
    assert after["created_at"] == before["created_at"]
    assert after["format_version"] == before["format_version"]


def test_a_newer_format_is_refused_before_any_write(copy_of_fixture: Path) -> None:
    conn = sqlite3.connect(copy_of_fixture)
    conn.execute(
        "UPDATE infinitydb_schema_meta SET value = ? WHERE key = 'format_version'",
        (str(format_contract.FORMAT_VERSION + 1),),
    )
    conn.commit()
    atoms_before = conn.execute("SELECT count(*) FROM l1_atoms").fetchone()[0]
    conn.close()

    with pytest.raises(format_contract.FutureFormatError) as raised:
        InfinityDB(str(copy_of_fixture))
    message = str(raised.value)
    assert f"v{format_contract.FORMAT_VERSION + 1}" in message
    assert "Upgrade InfinityDB" in message

    conn = sqlite3.connect(copy_of_fixture)
    assert conn.execute("SELECT count(*) FROM l1_atoms").fetchone()[0] == atoms_before
    # The refusal happened before DDL: the file still holds the newer version,
    # and no reader-side table was invented inside it.
    assert (
        conn.execute(
            "SELECT value FROM infinitydb_schema_meta WHERE key = 'format_version'"
        ).fetchone()[0]
        == str(format_contract.FORMAT_VERSION + 1)
    )
    conn.close()


def test_an_unstamped_file_is_adopted_as_v1(copy_of_fixture: Path) -> None:
    conn = sqlite3.connect(copy_of_fixture)
    conn.execute(
        "DELETE FROM infinitydb_schema_meta WHERE key IN ('format_version', "
        "'format_created_at')"
    )
    conn.commit()
    conn.close()
    assert format_contract.read_format(copy_of_fixture)["legacy"] is True

    engine = InfinityDB(str(copy_of_fixture))
    engine.close()

    info = format_contract.read_format(copy_of_fixture)
    assert info["legacy"] is False
    assert info["format_version"] == format_contract.FORMAT_VERSION
    assert info["created_at"] is not None


def test_a_sqlite_file_that_is_not_memory_is_refused(tmp_path: Path) -> None:
    other = tmp_path / "someone-elses.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE invoices (id INTEGER PRIMARY KEY, total REAL)")
    conn.commit()
    conn.close()
    with pytest.raises(format_contract.FormatError):
        format_contract.read_format(other)


def test_inspecting_a_file_is_read_only(tmp_path: Path) -> None:
    target = tmp_path / "v1.sqlite"
    shutil.copy2(FIXTURE, target)
    digest_before = target.read_bytes()
    format_contract.read_format(target)
    format_contract.describe(target)
    assert target.read_bytes() == digest_before
    assert not (tmp_path / "v1.sqlite-wal").exists()
    assert not (tmp_path / "v1.sqlite-shm").exists()


def test_describe_names_the_version_and_the_tenant(copy_of_fixture: Path) -> None:
    line = format_contract.describe(copy_of_fixture)
    assert "format v1" in line
    assert "2026-11-30" in line
    assert "\n" not in line
