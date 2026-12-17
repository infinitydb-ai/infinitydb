"""Two-writer merge: content copied, provenance preserved, nothing rewritten.

The HLC tests prove two writers can be *ordered*. These prove their stores can
be *combined* — which is the half of the roadmap item that was missing.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from infinitydb import format as format_contract
from infinitydb.core.engine import InfinityDB
from infinitydb.merge import merge, verify_merge


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pair(tmp_path: Path, *, user: str = "ada") -> tuple[Path, Path]:
    laptop = tmp_path / "laptop.sqlite"
    server = tmp_path / "server.sqlite"
    a = InfinityDB(str(laptop), writer_id="laptop")
    for i in range(4):
        a.add(f"I moved to Bengaluru in 2024, note {i}", user_id=user, session_id="s1")
    a.close()
    b = InfinityDB(str(server), writer_id="server")
    for i in range(3):
        b.add(f"I moved to Lisbon in 2026, note {i}", user_id=user, session_id="s2")
    b.close()
    return laptop, server


def test_merged_proofs_still_verify(tmp_path: Path) -> None:
    laptop, server = _pair(tmp_path)
    report = merge(laptop, server)

    assert report.copied["l1_atoms"] > 0
    assert report.conflicts == []
    result = verify_merge(laptop, server)
    assert result["ok"] is True
    assert result["atoms_checked"] == report.copied["l1_atoms"]
    assert result["proofs_failed"] == []

    # Both writers' memories are answerable from the target.
    db = InfinityDB(str(server))
    try:
        facts = [row["fact"] for row in db.recall("Bengaluru", user_id="ada", n=10)["results"]]
        assert any("Bengaluru" in fact for fact in facts)
        facts = [row["fact"] for row in db.recall("Lisbon", user_id="ada", n=10)["results"]]
        assert any("Lisbon" in fact for fact in facts)
    finally:
        db.close()


def test_merge_keeps_both_clock_chains_and_one_order(tmp_path: Path) -> None:
    laptop, server = _pair(tmp_path)
    merge(laptop, server)

    db = InfinityDB(str(server))
    try:
        order = db.verify_total_order("ada")
        assert order["ok"] is True
        writers = {
            row["writer"] for row in db.conn.execute("SELECT DISTINCT writer FROM l1_clocks")
        }
        assert writers == {"laptop", "server"}
        # The stamps are copied verbatim, so the merged timeline is a
        # single, verified order rather than two interleaved guesses.
        stamps = [row["stamp"] for row in db.timeline("ada")]
        assert stamps == sorted(stamps)
    finally:
        db.close()


def test_merge_is_idempotent(tmp_path: Path) -> None:
    laptop, server = _pair(tmp_path)
    first = merge(laptop, server)
    second = merge(laptop, server)

    assert second.copied["l1_atoms"] == 0
    assert second.skipped_duplicates["l1_atoms"] == first.copied["l1_atoms"]
    assert verify_merge(laptop, server)["ok"] is True


def test_merge_can_scope_to_one_user(tmp_path: Path) -> None:
    laptop = tmp_path / "laptop.sqlite"
    server = tmp_path / "server.sqlite"
    a = InfinityDB(str(laptop))
    a.add("Ada lives in Bengaluru", user_id="ada", session_id="s1")
    a.add("Grace lives in Lisbon", user_id="grace", session_id="s2")
    a.close()
    b = InfinityDB(str(server))
    b.close()

    report = merge(laptop, server, user_id="ada")
    db = InfinityDB(str(server))
    try:
        users = {
            row[0] for row in db.conn.execute("SELECT DISTINCT user_id FROM l1_atoms")
        }
        assert users == {"ada"}
        assert report.copied["l1_atoms"] == 1
    finally:
        db.close()


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    laptop = tmp_path / "laptop.sqlite"
    a = InfinityDB(str(laptop))
    a.add("Ada lives in Bengaluru", user_id="ada", session_id="s1")
    a.close()
    target = tmp_path / "new.sqlite"

    report = merge(laptop, target, dry_run=True)
    assert report.copied["l1_atoms"] > 0
    assert not target.exists()


def test_the_source_is_never_written_to(tmp_path: Path) -> None:
    laptop, server = _pair(tmp_path)
    before = _digest(laptop)
    before_format = format_contract.read_format(laptop)
    merge(laptop, server)
    assert _digest(laptop) == before
    assert format_contract.read_format(laptop) == before_format


def test_source_and_target_must_differ(tmp_path: Path) -> None:
    laptop, _ = _pair(tmp_path)
    with pytest.raises(ValueError):
        merge(laptop, laptop)


def test_windows_relations_and_procedures_travel_with_their_atoms(tmp_path: Path) -> None:
    laptop = tmp_path / "laptop.sqlite"
    server = tmp_path / "server.sqlite"
    a = InfinityDB(str(laptop))
    a.add("Ada works at Harrow Labs", user_id="ada", session_id="s1")
    a.add("Ada moved to Lisbon", user_id="ada", session_id="s2")
    atom_ids = [row[0] for row in a.conn.execute("SELECT id FROM l1_atoms ORDER BY ts")]
    assert len(atom_ids) >= 2
    a.link_facts(atom_ids[0], atom_ids[1], "caused_by", user_id="ada")
    a.add_procedure(
        trigger_pattern="deploy the service",
        steps=["run tests", "tag the release"],
        user_id="ada",
    )
    # Turn windows need speaker-labelled turns; seed one directly so the test
    # is about copying them, not about the parser's speaker detection.
    a.conn.execute(
        "INSERT INTO l1_turn_windows (atom_id, user_id, session_id, seq, "
        "turn_text, window_text, ts) VALUES (?, 'ada', 's1', 0, ?, ?, 1.0)",
        (atom_ids[0], "I work at Harrow Labs.", "I work at Harrow Labs."),
    )
    a.conn.commit()
    a.close()
    InfinityDB(str(server)).close()

    report = merge(laptop, server)
    db = InfinityDB(str(server))
    try:
        windows = db.conn.execute("SELECT atom_id FROM l1_turn_windows").fetchall()
        assert report.copied["l1_turn_windows"] == len(windows) == 1
        assert windows[0][0].endswith(f"__m{report.merge_tag}")
        edges = db.conn.execute(
            "SELECT old_atom_id, new_atom_id FROM l1_atom_relations"
        ).fetchall()
        assert len(edges) == 1
        # Both endpoints were remapped, and both exist.
        ids = {row[0] for row in db.conn.execute("SELECT id FROM l1_atoms")}
        assert edges[0][0] in ids and edges[0][1] in ids
        assert edges[0][0].endswith(f"__m{report.merge_tag}")
        assert db.conn.execute("SELECT COUNT(*) FROM l1_procedures").fetchone()[0] == 1
        proofs = db.conn.execute("SELECT COUNT(*) FROM l6_proof").fetchone()[0]
        assert proofs == db.conn.execute("SELECT COUNT(*) FROM l1_atoms").fetchone()[0]
    finally:
        db.close()


def test_a_log_whose_text_differs_is_refused_not_merged(tmp_path: Path) -> None:
    laptop, server = _pair(tmp_path)
    # Plant the source's log id in the target with different raw text: a hash
    # collision, which is the one case a merge must not paper over.
    src = sqlite3.connect(laptop)
    log_id = src.execute("SELECT id FROM l0_logs LIMIT 1").fetchone()[0]
    src.close()
    tgt = sqlite3.connect(server)
    tgt.execute(
        "INSERT INTO l0_logs (id, user_id, session_id, raw, metadata_json, ts) "
        "VALUES (?, 'ada', 'x', ?, NULL, 1.0)",
        (log_id, "different text entirely"),
    )
    tgt.commit()
    tgt.close()

    report = merge(laptop, server)
    assert any("different raw text" in line for line in report.conflicts)
    assert report.copied["l1_atoms"] == len(
        sqlite3.connect(laptop).execute("SELECT id FROM l1_atoms").fetchall()
    ) - 1
