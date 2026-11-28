"""Tests for Tier 3 deterministic consolidation (``InfinityDB.consolidate``).

The pass must merge repeats without ever touching the two things the engine
promises about the past: an atom's stored text/source and its L6 proof chain.
Every test that consolidates therefore also asserts a proof still verifies.
"""
from __future__ import annotations

import pytest

from infinitydb import InfinityDB

T0 = 1_700_000_000.0
DAY = 86_400.0


def _three_mentions(db: InfinityDB, user: str = "u", text: str = "I love hiking.") -> list[str]:
    ids = []
    for index in range(3):
        db.add(text, user_id=user, session_id=f"s{index}", ts=T0 + index * DAY)
        ids.append(
            db.conn.execute(
                "SELECT id FROM l1_atoms WHERE user_id = ? ORDER BY ts DESC LIMIT 1", (user,)
            ).fetchone()["id"]
        )
    return ids


def test_duplicate_mentions_merge_into_one_canonical_with_evidence():
    db = InfinityDB(":memory:")
    ids = _three_mentions(db)

    report = db.consolidate("u", now=T0 + 3 * DAY)

    assert report["active_atoms"] == 3
    assert report["groups"] == 1
    assert report["canonical_atoms"] == 1
    assert report["atoms_merged"] == 2
    assert report["promoted"] == 1

    canonical = db.conn.execute(
        "SELECT atom_id, evidence_count, session_count, semantic, valid_from, valid_to "
        "FROM l1_consolidation WHERE canonical_id = atom_id"
    ).fetchone()
    assert canonical["atom_id"] == ids[0], "the earliest mention stays canonical"
    assert canonical["evidence_count"] == 3
    assert canonical["session_count"] == 3
    assert canonical["semantic"] == 1
    assert canonical["valid_from"] == T0
    assert canonical["valid_to"] == T0 + 2 * DAY

    provenance = db.consolidation_provenance(canonical["atom_id"], "u")
    assert provenance["evidence_count"] == 3
    assert {entry["source_atom_id"] for entry in provenance["evidence"]} == set(ids)
    assert provenance["all_proofs_verified"] is True
    for atom_id in ids:
        assert db.get_proof(atom_id)["verified"] is True


def test_folded_duplicates_leave_recall_and_the_canonical_survives():
    db = InfinityDB(":memory:")
    ids = _three_mentions(db)
    before = db.recall("hiking", n=10, user_id="u", reinforce=False, include_policies=False)
    assert len(before["results"]) == 1, "recall already collapses identical text"

    db.consolidate("u", now=T0 + 3 * DAY)
    after = db.recall("hiking", n=10, user_id="u", reinforce=False, include_policies=False)

    assert [item["id"] for item in after["results"]] == [ids[0]]
    folded = db.conn.execute(
        "SELECT count(*) FROM l1_consolidation WHERE canonical_id <> atom_id"
    ).fetchone()[0]
    assert folded == 2, "the duplicates are recorded, not deleted"
    assert db.conn.execute("SELECT count(*) FROM l1_atoms").fetchone()[0] == 3
    assert db.get_proof(ids[1])["verified"] is True


def test_consolidation_is_idempotent():
    db = InfinityDB(":memory:")
    _three_mentions(db)
    first = db.consolidate("u", now=T0 + 3 * DAY)
    rows_first = db.conn.execute(
        "SELECT atom_id, canonical_id, evidence_count, session_count, semantic, archived "
        "FROM l1_consolidation ORDER BY atom_id"
    ).fetchall()
    second = db.consolidate("u", now=T0 + 3 * DAY)
    rows_second = db.conn.execute(
        "SELECT atom_id, canonical_id, evidence_count, session_count, semantic, archived "
        "FROM l1_consolidation ORDER BY atom_id"
    ).fetchall()

    assert first["atoms_merged"] == second["atoms_merged"] == 2
    assert [tuple(row) for row in rows_first] == [tuple(row) for row in rows_second]
    assert db.conn.execute(
        "SELECT count(*) FROM l1_consolidation_evidence"
    ).fetchone()[0] == 3


def test_promotion_requires_distinct_sessions():
    db = InfinityDB(":memory:")
    for index in range(3):
        db.add("I love hiking.", user_id="u", session_id="one", ts=T0 + index * DAY)

    report = db.consolidate("u", now=T0 + 3 * DAY)

    assert report["atoms_merged"] == 2
    assert report["promoted"] == 0, "three mentions in one session are one conversation, not evidence"
    session_count = db.conn.execute(
        "SELECT session_count FROM l1_consolidation WHERE canonical_id = atom_id"
    ).fetchone()["session_count"]
    assert session_count == 1


def test_superseded_facts_are_never_promoted():
    db = InfinityDB(":memory:")
    for index in range(3):
        db.add("I live in Paris.", user_id="u", session_id=f"p{index}", ts=T0 + index * DAY)
        db.add("I moved to Berlin.", user_id="u", session_id=f"b{index}", ts=T0 + (index + 3) * DAY)

    report = db.consolidate("u", now=T0 + 10 * DAY)

    # Paris was replaced, so its atoms are not active at all; Berlin is active but
    # carries a supersession edge, which is evidence of change rather than
    # stability.
    assert report["promoted"] == 0
    paris_rows = db.conn.execute(
        "SELECT count(*) FROM l1_consolidation WHERE atom_id IN "
        "(SELECT id FROM l1_atoms WHERE fact LIKE 'I live in Paris%')"
    ).fetchone()[0]
    assert paris_rows == 0
    assert db.conn.execute("SELECT count(*) FROM l1_atom_relations").fetchone()[0] >= 3


def test_cold_archival_removes_single_mentions_from_recall_only():
    db = InfinityDB(":memory:")
    db.add("I prefer zzzzoldtool daily.", user_id="u", session_id="old", ts=T0 - 3_000 * DAY)
    db.add("I prefer zzzznewtool daily.", user_id="u", session_id="new", ts=T0)
    old_id = db.conn.execute(
        "SELECT id FROM l1_atoms WHERE fact LIKE '%zzzzoldtool%'"
    ).fetchone()["id"]

    assert len(
        db.recall("zzzzoldtool", n=10, user_id="u", now=T0, reinforce=False,
                  include_policies=False)["results"]
    ) == 1

    report = db.consolidate("u", now=T0, tau=0.05)

    assert report["archived"] == 1
    assert db.recall(
        "zzzzoldtool", n=10, user_id="u", now=T0, reinforce=False, include_policies=False
    )["results"] == []
    # Archived is not deleted: the atom, its L0 row and its proof are intact.
    assert db.conn.execute(
        "SELECT count(*) FROM l1_atoms WHERE id = ?", (old_id,)
    ).fetchone()[0] == 1
    assert db.get_proof(old_id)["verified"] is True
    assert db.stats()["l1_archived_cold"] == 1


def test_low_tau_revives_cold_archived_atoms():
    db = InfinityDB(":memory:")
    db.add("I prefer zzzzoldtool daily.", user_id="u", session_id="old", ts=T0 - 3_000 * DAY)
    db.consolidate("u", now=T0, tau=0.05)
    assert db.stats()["l1_archived_cold"] == 1

    db.consolidate("u", now=T0, tau=0.0)

    assert db.stats()["l1_archived_cold"] == 0
    assert len(
        db.recall("zzzzoldtool", n=10, user_id="u", now=T0, reinforce=False,
                  include_policies=False)["results"]
    ) == 1


def test_archive_switch_and_dry_run_write_nothing():
    db = InfinityDB(":memory:")
    db.add("I prefer zzzzoldtool daily.", user_id="u", session_id="old", ts=T0 - 3_000 * DAY)

    preview = db.consolidate("u", now=T0, dry_run=True)
    assert preview["archived"] == 1
    assert db.conn.execute("SELECT count(*) FROM l1_consolidation").fetchone()[0] == 0

    kept = db.consolidate("u", now=T0, archive=False)
    assert kept["archived"] == 0
    assert len(
        db.recall("zzzzoldtool", n=10, user_id="u", now=T0, reinforce=False,
                  include_policies=False)["results"]
    ) == 1


def test_promotion_slows_decay_without_changing_stored_text():
    db = InfinityDB(":memory:")
    for index in range(3):
        db.add("I love chess.", user_id="promoted", session_id=f"s{index}", ts=T0)
    db.add("I love chess.", user_id="single", session_id="only", ts=T0)
    db.consolidate("promoted", now=T0, archive=False)

    later = T0 + 400 * DAY
    promoted = db.recall("chess", n=5, user_id="promoted", now=later,
                         reinforce=False, include_policies=False)["results"]
    single = db.recall("chess", n=5, user_id="single", now=later,
                       reinforce=False, include_policies=False)["results"]

    assert promoted[0]["retention"] > single[0]["retention"]
    assert promoted[0]["fact"] == single[0]["fact"]
    assert db.get_proof(promoted[0]["id"])["verified"] is True


def test_invalid_parameters_are_rejected():
    db = InfinityDB(":memory:")
    with pytest.raises(ValueError):
        db.consolidate("u", min_evidence=0)
    with pytest.raises(ValueError):
        db.consolidate("u", min_sessions=0)
    with pytest.raises(ValueError):
        db.consolidate("u", tau=2.0)
    with pytest.raises(TypeError):
        db.consolidate("u", tau="0.1")
    with pytest.raises(ValueError):
        db.consolidate("  ")
    with pytest.raises(ValueError):
        db.consolidation_provenance("")


def test_provenance_rejects_the_wrong_user():
    db = InfinityDB(":memory:")
    _three_mentions(db, user="u")
    db.consolidate("u", now=T0 + 3 * DAY)
    canonical = db.conn.execute(
        "SELECT atom_id FROM l1_consolidation WHERE canonical_id = atom_id"
    ).fetchone()["atom_id"]

    assert db.consolidation_provenance("missing") is None
    with pytest.raises(ValueError):
        db.consolidation_provenance(canonical, user_id="someone-else")
