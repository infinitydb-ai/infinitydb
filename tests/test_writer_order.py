"""Multi-writer ordering: the engine, not the alphabet soup.

The claim under test is narrow and checkable: when a caller opens the engine with
a ``writer_id``, every atom gets a hybrid logical clock stamp, those stamps form
one strict total order that Python and SQLite agree on, and a restart never
reissues one. Without ``writer_id`` nothing is written at all — the default path
and its measured ingest timing are untouched.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from infinitydb.core.engine import InfinityDB
from infinitydb.hlc import parse_stamp, total_order

CONVERSATION = (
    "I live in Bengaluru. I work at Harrow Labs. My name is Ada Okafor. "
    "I prefer Rust. My budget is 40 lakh rupees."
)


def test_the_default_path_writes_no_clock_rows(tmp_path: Path) -> None:
    engine = InfinityDB(str(tmp_path / "plain.sqlite"))
    try:
        engine.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0)
        assert engine.clock is None
        assert engine.stats()["writer_id"] is None
        assert engine.timeline("ada") == []
        assert (
            engine.conn.execute("SELECT count(*) FROM l1_clocks").fetchone()[0] == 0
        )
    finally:
        engine.close()


def test_every_atom_gets_a_stamp_in_one_total_order(tmp_path: Path) -> None:
    engine = InfinityDB(str(tmp_path / "one.sqlite"), writer_id="laptop")
    try:
        for index in range(3):
            engine.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0 + index)
        timeline = engine.timeline("ada")
        assert timeline and len(timeline) == engine.stats()["l1_atom_facts"]
        stamps = [row["stamp"] for row in timeline]
        assert stamps == sorted(stamps)
        assert stamps == total_order(stamps)
        assert {row["writer"] for row in timeline} == {"laptop"}
        report = engine.verify_total_order("ada")
        assert report["ok"] is True, report["problems"]
        assert report["stamps"] == len(stamps)
        assert report["writers"] == ["laptop"]
    finally:
        engine.close()


def test_a_restart_continues_above_the_last_stamp(tmp_path: Path) -> None:
    path = str(tmp_path / "restart.sqlite")
    engine = InfinityDB(path, writer_id="laptop")
    engine.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0)
    last_before = engine.timeline("ada")[-1]["stamp"]
    engine.close()

    engine = InfinityDB(path, writer_id="laptop")
    try:
        # The wall clock has not moved; without persisted state this would
        # reissue the same millisecond and the order would stop being total.
        first_after = engine.clock.tick() if engine.clock else None
        assert first_after is not None and first_after > last_before
        engine.add(CONVERSATION, user_id="ada", ts=1_795_996_900.0)
        stamps = [row["stamp"] for row in engine.timeline("ada")]
        assert stamps == sorted(stamps)
        assert len(set(stamps)) == len(stamps)
        assert engine.verify_total_order("ada")["ok"] is True
    finally:
        engine.close()


def test_two_writers_build_one_order_after_exchanging_a_stamp(tmp_path: Path) -> None:
    left = InfinityDB(str(tmp_path / "left.sqlite"), writer_id="a-laptop")
    right = InfinityDB(str(tmp_path / "right.sqlite"), writer_id="b-server")
    try:
        left.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0)
        left_stamp = left.timeline("ada")[-1]["stamp"]

        # The server learns how far the laptop got before it writes, which is the
        # receive rule this test exists to exercise.
        assert right.clock is not None
        right.clock.observe(left_stamp)
        right.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0)
        right_stamp = right.timeline("ada")[-1]["stamp"]
        assert right_stamp > left_stamp

        merged = [row["stamp"] for row in left.timeline("ada")] + [
            row["stamp"] for row in right.timeline("ada")
        ]
        ordered = total_order(merged)
        assert len(ordered) == len(set(merged))
        # One order over both files, and it starts with the earlier writer.
        assert parse_stamp(ordered[0])[2] == "a-laptop"
        assert parse_stamp(ordered[-1])[2] == "b-server"
    finally:
        left.close()
        right.close()


def test_a_second_writer_id_on_the_same_file_is_refused(tmp_path: Path) -> None:
    path = str(tmp_path / "owned.sqlite")
    engine = InfinityDB(path, writer_id="laptop")
    engine.add(CONVERSATION, user_id="ada")
    engine.close()
    with pytest.raises(ValueError) as raised:
        InfinityDB(path, writer_id="server")
    assert "one node id per file" in str(raised.value)


def test_the_unique_index_rejects_a_duplicate_stamp(tmp_path: Path) -> None:
    engine = InfinityDB(str(tmp_path / "unique.sqlite"), writer_id="laptop")
    try:
        engine.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0)
        first = engine.timeline("ada")[0]
        with pytest.raises(sqlite3.IntegrityError):
            engine.conn.execute(
                "INSERT INTO l1_clocks (atom_id, user_id, writer, stamp) "
                "VALUES (?, ?, ?, ?)",
                ("L1_duplicate_probe", "ada", first["writer"], first["stamp"]),
            )
    finally:
        engine.close()


def test_a_duplicate_stamp_is_reported_as_a_broken_order(tmp_path: Path) -> None:
    engine = InfinityDB(str(tmp_path / "dup.sqlite"), writer_id="laptop")
    try:
        engine.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0)
        first = engine.timeline("ada")[0]
        # Simulate a table that predates the UNIQUE invariant: same rows, no
        # constraint. The verifier has to catch the duplicate itself, because a
        # report that trusts the schema cannot audit a file it did not create.
        engine.conn.execute("ALTER TABLE l1_clocks RENAME TO l1_clocks_unconstrained")
        engine.conn.execute(
            "CREATE TABLE l1_clocks (atom_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, "
            "writer TEXT NOT NULL, stamp TEXT NOT NULL)"
        )
        engine.conn.execute(
            "INSERT INTO l1_clocks SELECT * FROM l1_clocks_unconstrained"
        )
        engine.conn.execute("DROP TABLE l1_clocks_unconstrained")
        engine.conn.execute(
            "INSERT INTO l1_clocks (atom_id, user_id, writer, stamp) VALUES (?, ?, ?, ?)",
            ("L1_duplicate_probe", "ada", first["writer"], first["stamp"]),
        )
        report = engine.verify_total_order("ada")
        assert report["ok"] is False
        assert any("same node id" in problem for problem in report["problems"])
    finally:
        engine.close()


def test_stamps_are_readable_in_sqlite_order_too(tmp_path: Path) -> None:
    path = tmp_path / "sqlite-order.sqlite"
    engine = InfinityDB(str(path), writer_id="laptop")
    for index in range(4):
        engine.add(CONVERSATION, user_id="ada", ts=1_795_996_800.0 + index)
    from_python = [row["stamp"] for row in engine.timeline("ada")]
    engine.close()

    conn = sqlite3.connect(path)
    try:
        from_sqlite = [
            row[0]
            for row in conn.execute(
                "SELECT stamp FROM l1_clocks WHERE user_id = 'ada' ORDER BY stamp"
            )
        ]
    finally:
        conn.close()
    assert from_python == from_sqlite
