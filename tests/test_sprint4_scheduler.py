"""Step 1: the idempotent consolidation scheduler.

The counter is part of the database, so these tests also pin that a reopen
resumes the schedule instead of silently restarting it.
"""
from __future__ import annotations

import pytest

from infinitydb import InfinityDB


def test_auto_consolidation_fires_on_the_configured_interval():
    db = InfinityDB(auto_consolidate_every=2, auto_consolidate_tau=0.05)
    db.add("I live in Berlin.", user_id="sched")
    assert db.last_auto_consolidation is None

    db.add("I visited Lisbon last year.", user_id="sched")
    report = db.last_auto_consolidation
    assert report is not None
    assert report["tau"] == 0.05
    assert report["user_id"] == "sched"
    assert report["dry_run"] is False

    db.add("I prefer dark mode.", user_id="sched")
    # Count is 3, so the pass from write 2 is still the latest.
    assert db.last_auto_consolidation is report

    db.add("I prefer short replies.", user_id="sched")
    assert db.last_auto_consolidation is not report
    counter = db.conn.execute(
        "SELECT write_count, last_consolidated_at FROM l1_write_counts WHERE user_id = ?",
        ("sched",),
    ).fetchone()
    assert counter["write_count"] == 4
    assert counter["last_consolidated_at"] is not None


def test_auto_consolidation_is_idempotent_and_matches_a_manual_pass():
    db = InfinityDB(auto_consolidate_every=2)
    db.add("I like tea.", user_id="idem")
    db.add("I like coffee.", user_id="idem")
    auto = db.last_auto_consolidation
    assert auto is not None

    again = db.consolidate(user_id="idem", tau=db.auto_consolidate_tau)
    for key in ("active_atoms", "groups", "atoms_merged", "promoted", "archived",
                "evidence_pointers"):
        assert again[key] == auto[key], key
    # A second immediate pass changes nothing, which is what makes scheduling safe.
    third = db.consolidate(user_id="idem", tau=db.auto_consolidate_tau)
    assert third["atoms_merged"] == again["atoms_merged"]
    assert third["archived"] == again["archived"]


def test_schedule_resumes_after_reopen(tmp_path):
    path = str(tmp_path / "scheduled.db")
    db = InfinityDB(path, auto_consolidate_every=3)
    db.add("I live in Paris.", user_id="persist")
    db.add("I work at a bank.", user_id="persist")
    db.conn.close()

    reopened = InfinityDB(path, auto_consolidate_every=3)
    assert reopened.last_auto_consolidation is None
    reopened.add("I prefer window seats.", user_id="persist")
    assert reopened.last_auto_consolidation is not None
    counter = reopened.conn.execute(
        "SELECT write_count FROM l1_write_counts WHERE user_id = ?", ("persist",)
    ).fetchone()
    assert counter["write_count"] == 3


def test_counts_are_per_scope():
    db = InfinityDB(auto_consolidate_every=2)
    db.add("I live in Rome.", user_id="a")
    db.add("I live in Oslo.", user_id="b")
    assert db.last_auto_consolidation is None
    db.add("I prefer aisle seats.", user_id="a")
    assert db.last_auto_consolidation is not None
    assert db.last_auto_consolidation["user_id"] == "a"


def test_scheduler_is_off_by_default_and_validates_its_arguments():
    db = InfinityDB()
    db.add("I prefer green tea.", user_id="default-off")
    assert "l1_write_counts" in {
        row["name"] for row in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert db.conn.execute("SELECT count(*) FROM l1_write_counts").fetchone()[0] == 0
    assert db.last_auto_consolidation is None

    for bad in (0, -1):
        with pytest.raises(ValueError, match="auto_consolidate_every"):
            InfinityDB(auto_consolidate_every=bad)
    with pytest.raises(ValueError, match="auto_consolidate_every"):
        InfinityDB(auto_consolidate_every=True)
    for tau in (-0.1, 1.5, float("nan")):
        with pytest.raises(ValueError, match="auto_consolidate_tau"):
            InfinityDB(auto_consolidate_every=2, auto_consolidate_tau=tau)
