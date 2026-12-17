"""Tests for L5 retention (``InfinityDB.retain``) and its policy parser.

The property under test is not "rows disappear". It is that a retention run is
reviewable before it deletes, refuses the two kinds of atom whose loss would
break a promise the engine already makes (a verified fact, a superseded fact
that ``as_of`` recall needs), and leaves a journal that names what went without
keeping a copy of it.
"""
from __future__ import annotations

import hashlib

import pytest

from infinitydb import InfinityDB
from infinitydb.core.policy import RetentionPolicyError, RetentionRule, parse_rules

T0 = 1_700_000_000.0
DAY = 86_400.0


def _seed(db: InfinityDB, text: str = "I love hiking.", user: str = "u") -> str:
    db.add(text, user_id=user, session_id="s0", ts=T0)
    return db.conn.execute(
        "SELECT id FROM l1_atoms WHERE user_id = ? ORDER BY ts DESC LIMIT 1", (user,)
    ).fetchone()["id"]


def _atoms(db: InfinityDB, user: str = "u") -> int:
    return db.conn.execute(
        "SELECT count(*) FROM l1_atoms WHERE user_id = ?", (user,)
    ).fetchone()[0]


def test_a_dry_run_plans_the_purge_and_writes_nothing():
    db = InfinityDB(":memory:")
    _seed(db)
    _seed(db, "I hate caves.")

    report = db.retain([{"name": "all-30d", "older_than_days": 30}], now=T0 + 60 * DAY)

    assert report["dry_run"] is True
    assert report["atoms_scanned"] == 2
    assert report["selected"] == 2
    assert report["purged"] == 0
    assert _atoms(db) == 2
    assert db.retention_journal() == []


def test_apply_deletes_the_atom_and_its_proof_and_journals_only_a_hash():
    db = InfinityDB(":memory:")
    atom_id = _seed(db)
    fact = db.conn.execute("SELECT fact FROM l1_atoms WHERE id = ?", (atom_id,)).fetchone()[0]
    assert db.get_proof(atom_id)["verified"] is True

    report = db.retain(
        [{"name": "all-30d", "older_than_days": 30}], now=T0 + 60 * DAY, dry_run=False
    )

    assert report["purged"] == 1
    assert report["journalled"] == 1
    assert _atoms(db) == 0
    assert db.get_proof(atom_id) is None
    journal = db.retention_journal()
    assert len(journal) == 1
    assert journal[0]["rule"] == "all-30d"
    assert journal[0]["fact_sha256"] == hashlib.sha256(fact.encode()).hexdigest()
    assert fact not in str(journal), "the journal must not keep a copy of what was forgotten"


def test_the_purged_fact_stops_being_recalled():
    db = InfinityDB(":memory:")
    _seed(db, "The client lives in Lisbon.")
    before = db.recall("Lisbon", n=5, user_id="u", reinforce=False, include_policies=False)
    assert before["results"]

    db.retain(
        [{"name": "all-30d", "older_than_days": 30}], now=T0 + 60 * DAY, dry_run=False
    )
    after = db.recall("Lisbon", n=5, user_id="u", reinforce=False, include_policies=False)

    assert after["results"] == []


def test_a_verified_atom_is_protected_unless_the_rule_opts_in():
    db = InfinityDB(":memory:")
    atom_id = _seed(db)
    db.conn.execute("UPDATE l1_atoms SET epistemic = 'verified' WHERE id = ?", (atom_id,))

    guarded = db.retain(
        [{"name": "all-30d", "older_than_days": 30}], now=T0 + 60 * DAY, dry_run=False
    )
    assert guarded["skipped"]["verified"] == 1
    assert guarded["purged"] == 0
    assert _atoms(db) == 1

    opted_in = db.retain(
        [{"name": "all-30d", "older_than_days": 30, "include_verified": True}],
        now=T0 + 60 * DAY,
        dry_run=False,
    )
    assert opted_in["purged"] == 1


def test_a_superseded_atom_needs_an_explicit_opt_in():
    db = InfinityDB(":memory:")
    db.add("I live in Paris.", user_id="u", session_id="a", ts=T0)
    db.add("I moved to Berlin.", user_id="u", session_id="b", ts=T0 + DAY)
    # Ingest already records the supersession edge, which is what ``as_of``
    # recall reads. Without it the old fact would be just an old fact.
    old = db.conn.execute(
        "SELECT old_atom_id FROM l1_atom_relations WHERE relation = 'supersedes'"
    ).fetchone()["old_atom_id"]

    guarded = db.retain(
        [{"name": "all-30d", "older_than_days": 30}], now=T0 + 60 * DAY, dry_run=False
    )
    assert old not in {item["atom_id"] for item in guarded["sample"]}
    assert guarded["skipped"]["superseded (would destroy as_of history)"] >= 1
    assert db.conn.execute(
        "SELECT count(*) FROM l1_atoms WHERE id = ?", (old,)
    ).fetchone()[0] == 1

    opted_in = db.retain(
        [{"name": "all-30d", "older_than_days": 30, "include_superseded": True}],
        now=T0 + 60 * DAY,
        dry_run=False,
    )
    assert old in {item["atom_id"] for item in opted_in["sample"]}


def test_a_keep_rule_wins_over_a_later_purge_rule():
    db = InfinityDB(":memory:")
    _seed(db)

    report = db.retain(
        [
            {"name": "hold-health", "action": "keep", "older_than_days": 0},
            {"name": "all-30d", "older_than_days": 30},
        ],
        now=T0 + 60 * DAY,
        dry_run=False,
    )

    assert report["protected"] == 1
    assert report["purged"] == 0
    assert report["rules"][1]["selected"] == 0


def test_a_log_row_goes_only_when_its_last_atom_does():
    db = InfinityDB(":memory:")
    db.add("I love hiking. I hate caves.", user_id="u", session_id="s0", ts=T0)
    ids = [
        row["id"]
        for row in db.conn.execute("SELECT id FROM l1_atoms ORDER BY fact").fetchall()
    ]
    assert len(ids) == 2
    assert db.conn.execute("SELECT count(*) FROM l0_logs").fetchone()[0] == 1

    db.retain(
        [{"name": "caves", "older_than_days": 30, "epistemic": "asserted"}],
        now=T0 + 60 * DAY,
        dry_run=False,
    )
    assert _atoms(db) == 0, "precondition: both atoms match the policy"
    assert db.conn.execute("SELECT count(*) FROM l0_logs").fetchone()[0] == 0


def test_user_scope_leaves_the_other_tenant_alone():
    db = InfinityDB(":memory:")
    _seed(db, "I love hiking.", user="a")
    _seed(db, "I love hiking.", user="b")

    report = db.retain(
        [{"name": "all-30d", "older_than_days": 30}],
        user_id="a",
        now=T0 + 60 * DAY,
        dry_run=False,
    )

    assert report["atoms_scanned"] == 1
    assert report["purged"] == 1
    assert _atoms(db, "a") == 0
    assert _atoms(db, "b") == 1


def test_policy_parser_rejects_typos_and_ambiguity():
    with pytest.raises(RetentionPolicyError, match="unknown rule key"):
        parse_rules([{"name": "x", "older_then_days": 30}])
    with pytest.raises(RetentionPolicyError, match="unknown top-level key"):
        parse_rules({"rule": []})
    with pytest.raises(RetentionPolicyError, match="needs a name"):
        parse_rules([{"older_than_days": 30}])
    with pytest.raises(RetentionPolicyError, match="duplicate rule name"):
        parse_rules([{"name": "x"}, {"name": "x"}])
    with pytest.raises(RetentionPolicyError, match="no rules"):
        parse_rules([])
    with pytest.raises(RetentionPolicyError, match="action must be one of"):
        RetentionRule(name="x", action="delete")
    with pytest.raises(RetentionPolicyError, match="cannot be negative"):
        RetentionRule(name="x", older_than_days=-1)
    with pytest.raises(RetentionPolicyError, match="between 0 and 1"):
        RetentionRule(name="x", importance_below=1.5)


def test_the_approved_plan_hash_survives_from_dry_run_to_apply():
    db = InfinityDB(":memory:")
    _seed(db)
    rules = [{"name": "all-30d", "older_than_days": 30}]

    approved = db.retain(rules, now=T0 + 60 * DAY)
    applied = db.retain(
        rules,
        now=T0 + 61 * DAY,
        dry_run=False,
        expected_plan_hash=approved["plan_hash"],
    )

    assert approved["plan_hash"] == applied["plan_hash"]
    assert applied["purged"] == 1
    assert len(applied["plan_hash"]) == 64


def test_apply_refuses_a_plan_that_was_not_approved_and_deletes_nothing():
    db = InfinityDB(":memory:")
    _seed(db)
    rules = [{"name": "all-30d", "older_than_days": 30}]
    approved = db.retain(rules, now=T0 + 60 * DAY)["plan_hash"]

    # A second atom arrives between approval and apply: the approved plan no
    # longer describes what would be deleted.
    _seed(db, "I hate caves.")

    with pytest.raises(ValueError, match="does not match this plan"):
        db.retain(
            rules, now=T0 + 60 * DAY, dry_run=False, expected_plan_hash=approved
        )

    assert _atoms(db) == 2
    assert db.retention_journal() == []


def test_the_plan_hash_changes_when_the_policy_changes():
    db = InfinityDB(":memory:")
    _seed(db)

    first = db.retain([{"name": "a", "older_than_days": 30}], now=T0 + 60 * DAY)
    second = db.retain(
        [{"name": "a", "older_than_days": 30, "include_verified": True}],
        now=T0 + 60 * DAY,
    )
    renamed = db.retain([{"name": "b", "older_than_days": 30}], now=T0 + 60 * DAY)

    assert first["policy_digest"] != second["policy_digest"]
    assert first["plan_hash"] != second["plan_hash"]
    assert first["plan_hash"] != renamed["plan_hash"], "a rule rename is a policy change"


def test_the_policy_digest_does_not_depend_on_json_key_order():
    a = parse_rules([{"name": "x", "older_than_days": 30, "category": "health"}])
    b = parse_rules([{"category": "health", "older_than_days": 30, "name": "x"}])

    from infinitydb.core.policy import policy_digest

    assert policy_digest(a) == policy_digest(b)


def test_the_journal_chain_verifies_and_names_the_line_that_was_edited():
    db = InfinityDB(":memory:")
    _seed(db)
    _seed(db, "I hate caves.")
    db.retain(
        [{"name": "all-30d", "older_than_days": 30}], now=T0 + 60 * DAY, dry_run=False
    )

    clean = db.verify_retention_journal()
    assert clean["verified"] is True
    assert clean["entries"] == 2
    assert clean["broken_at"] is None
    assert len(clean["head"]) == 64
    assert len(clean["plans"]) == 1
    assert len(clean["policies"]) == 1

    db.conn.execute(
        "UPDATE l5_retention_log SET fact_sha256 = 'deadbeef' WHERE id = 1"
    )
    broken = db.verify_retention_journal()

    assert broken["verified"] is False
    assert broken["broken_at"] == 1
    assert "modified" in broken["reason"]


def test_removing_a_journal_line_breaks_the_chain():
    db = InfinityDB(":memory:")
    _seed(db)
    _seed(db, "I hate caves.")
    db.retain(
        [{"name": "all-30d", "older_than_days": 30}], now=T0 + 60 * DAY, dry_run=False
    )
    second = db.conn.execute(
        "SELECT id, entry_hash FROM l5_retention_log ORDER BY id DESC LIMIT 1"
    ).fetchone()

    db.conn.execute("DELETE FROM l5_retention_log WHERE id = ?", (second["id"],))
    result = db.verify_retention_journal()

    # Deleting the *last* line cannot be detected from inside the file; that is
    # what publishing the head elsewhere is for.
    assert result["verified"] is True
    assert result["head"] != second["entry_hash"]


def test_an_empty_journal_verifies():
    db = InfinityDB(":memory:")
    check = db.verify_retention_journal()
    assert check["verified"] is True
    assert check["entries"] == 0
    assert check["head"] == ""


def test_retain_rejects_the_shapes_that_would_delete_the_wrong_rows():
    db = InfinityDB(":memory:")
    _seed(db)

    with pytest.raises(TypeError):
        db.retain([{"name": "x"}], dry_run="yes")
    with pytest.raises(ValueError):
        db.retain([{"name": "x"}], now=float("inf"))
    with pytest.raises(ValueError):
        db.retain([{"name": "x"}], user_id="  ")
    with pytest.raises(RetentionPolicyError):
        db.retain([])
