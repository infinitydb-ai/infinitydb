"""The format upgrade tool, exercised by an actual upgrade.

A tool that has never upgraded a file is a promise. These tests build a real
v1 -> v2 step (a column plus a stamp bump), run it, and check that the memory and
its proofs come out the other side intact.

This is the *format* upgrade, not ``infinitydb.migrate`` (the mem0 importer).
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from infinitydb import format as format_contract
from infinitydb import format_migrate as upgrade_module
from infinitydb.core.engine import InfinityDB
from infinitydb.format_migrate import FormatUpgradeError, upgrade


def _store(path: Path, *, atoms: int = 3) -> None:
    db = InfinityDB(str(path), writer_id="laptop")
    for i in range(atoms):
        db.add(f"I worked at Harrow Labs in Bengaluru, year {2020 + i}", user_id="ada")
    db.close()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _un_stamp(path: Path) -> None:
    """Turn a v1 file into a legacy (pre-stamp) one, without touching the rest."""
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM infinitydb_schema_meta WHERE key = 'format_version'")
    conn.commit()
    conn.close()


def test_a_legacy_file_is_adopted_as_v1(tmp_path: Path) -> None:
    source = tmp_path / "old.sqlite"
    _store(source)
    _un_stamp(source)
    assert format_contract.read_format(source)["legacy"] is True

    target = tmp_path / "new.sqlite"
    report = upgrade(source, target)

    assert report.from_version is None
    assert report.to_version == format_contract.FORMAT_VERSION
    assert report.atoms == 3
    assert report.proofs_failed == []
    assert format_contract.read_format(target)["format_version"] == 1
    assert format_contract.read_format(target)["legacy"] is False


def test_a_current_file_is_copied_and_still_verifies(tmp_path: Path) -> None:
    source = tmp_path / "v1.sqlite"
    _store(source)
    target = tmp_path / "copy.sqlite"

    report = upgrade(source, target)
    assert report.changed is False
    assert report.steps == []
    assert report.atoms == 3
    assert report.ok is True
    # Same bytes in, same bytes out, when there is nothing to upgrade.
    assert _digest(source) == _digest(target)


def test_a_registered_step_runs_and_the_old_data_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "v1.sqlite"
    _store(source)

    def to_v2(conn: sqlite3.Connection) -> None:
        conn.execute(
            "ALTER TABLE l1_atoms ADD COLUMN extraction TEXT NOT NULL DEFAULT 'lexical'"
        )

    upgrade_module.register_step(1, to_v2)
    monkeypatch.setattr(format_contract, "FORMAT_VERSION", 2)
    monkeypatch.setattr(upgrade_module.format_contract, "FORMAT_VERSION", 2)
    target = tmp_path / "v2.sqlite"
    try:
        report = upgrade(source, target)
    finally:
        upgrade_module._STEPS.pop(1, None)

    assert report.steps == [1]
    assert report.changed is True
    assert report.to_version == 2
    assert report.ok is True
    assert report.proofs_checked == report.atoms == 3
    assert format_contract.read_format(target)["format_version"] == 2

    conn = sqlite3.connect(target)
    try:
        values = {row[0] for row in conn.execute("SELECT extraction FROM l1_atoms")}
    finally:
        conn.close()
    assert values == {"lexical"}

    # And the upgraded file is still a working memory.
    db = InfinityDB(str(target))
    try:
        hits = db.recall("Bengaluru", user_id="ada", n=5)["results"]
        assert hits
        assert db.verify_total_order("ada")["ok"] is True
    finally:
        db.close()


def test_a_reader_refuses_to_upgrade_a_newer_file(tmp_path: Path) -> None:
    source = tmp_path / "future.sqlite"
    _store(source)
    conn = sqlite3.connect(source)
    conn.execute(
        "UPDATE infinitydb_schema_meta SET value = '99' WHERE key = 'format_version'"
    )
    conn.commit()
    conn.close()

    with pytest.raises(FormatUpgradeError):
        upgrade(source, tmp_path / "out.sqlite")


def test_dry_run_writes_no_target(tmp_path: Path) -> None:
    source = tmp_path / "v1.sqlite"
    _store(source)
    target = tmp_path / "out.sqlite"

    report = upgrade(source, target, dry_run=True)
    assert report.atoms == 3
    assert report.ok is True
    assert not target.exists()


def test_in_place_keeps_a_backup(tmp_path: Path) -> None:
    source = tmp_path / "v1.sqlite"
    _store(source)
    before = _digest(source)

    report = upgrade(source, in_place=True)
    assert report.backup is not None
    assert Path(report.backup).exists()
    assert _digest(Path(report.backup)) == before
    assert report.ok is True


def test_a_failing_step_leaves_no_half_written_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "v1.sqlite"
    _store(source)

    def broken(conn: sqlite3.Connection) -> None:
        conn.execute("ALTER TABLE l1_atoms ADD COLUMN half TEXT")
        raise RuntimeError("interrupted")

    upgrade_module.register_step(1, broken)
    monkeypatch.setattr(format_contract, "FORMAT_VERSION", 2)
    monkeypatch.setattr(upgrade_module.format_contract, "FORMAT_VERSION", 2)
    target = tmp_path / "v2.sqlite"
    try:
        with pytest.raises(FormatUpgradeError):
            upgrade(source, target)
    finally:
        upgrade_module._STEPS.pop(1, None)

    assert not target.exists()
    # The source is untouched and still readable.
    assert format_contract.read_format(source)["format_version"] == 1


def test_an_existing_target_needs_overwrite(tmp_path: Path) -> None:
    source = tmp_path / "v1.sqlite"
    _store(source)
    target = tmp_path / "taken.sqlite"
    target.write_bytes(b"someone else's data")

    with pytest.raises(FileExistsError):
        upgrade(source, target)
    assert target.read_bytes() == b"someone else's data"

    report = upgrade(source, target, overwrite=True)
    assert report.ok is True
