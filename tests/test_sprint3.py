"""Sprint 3: bi-temporality, typed edges, procedures and epistemic state.

Each test asserts one externally visible behaviour, so a regression in the
schema, the write path or the ranking shows up as a failing claim rather than a
changed number in a benchmark artifact.
"""
import sqlite3
import time

import pytest

from infinitydb import InfinityDB

DAY = 86400.0


def atom_of(db, log_id):
    return db.conn.execute(
        "SELECT id, ts, valid_from, valid_to, recorded_at, epistemic "
        "FROM l1_atoms WHERE source_id = ?",
        (log_id,),
    ).fetchone()


def test_dual_clock_reads_separate_event_time_from_transaction_time():
    db = InfinityDB()
    t1 = time.time() - 30 * DAY
    t2 = time.time() - 10 * DAY
    db.add(
        "I keep my passport in the blue drawer.",
        user_id="dual",
        recorded_at=t1,
    )
    db.add(
        "I moved the passport to the safe.",
        user_id="dual",
        recorded_at=t2,
    )

    both = db.recall("passport", user_id="dual")
    assert len(both["results"]) == 2

    # What the store had learned by t1: only the first write.
    earlier = db.recall("passport", user_id="dual", recorded_before=t1)
    assert len(earlier["results"]) == 1
    assert "blue drawer" in earlier["results"][0]["fact"]

    # Transaction time is strict, so a timestamp before any write sees nothing.
    assert db.recall("passport", user_id="dual", recorded_before=t1 - DAY)["results"] == []

    with pytest.raises(ValueError, match="finite Unix timestamp"):
        db.recall("passport", user_id="dual", recorded_before=float("nan"))
    with pytest.raises(TypeError, match="expand_relations"):
        db.recall("passport", user_id="dual", expand_relations="yes")


def test_add_rejects_non_finite_recorded_at():
    db = InfinityDB()
    with pytest.raises(ValueError, match="recorded_at"):
        db.add("Anything.", user_id="bad-clock", recorded_at=float("inf"))
    with pytest.raises(ValueError, match="recorded_at"):
        db.add("Anything.", user_id="bad-clock", recorded_at=True)


def test_supersession_closes_the_interval_once_and_guards_time():
    db = InfinityDB()
    # Auto-supersession off, so the manual call below is what closes the interval.
    old_log = db.add("I live in Berlin.", user_id="interval", auto_supersede=False)
    new_log = db.add("I moved to Lisbon.", user_id="interval", auto_supersede=False)
    old, new = atom_of(db, old_log), atom_of(db, new_log)

    assert old["valid_to"] is None and new["valid_to"] is None
    assert old["valid_from"] == pytest.approx(old["ts"])
    assert old["recorded_at"] > 0

    db.supersede_fact(old["id"], new["id"], "interval")
    closed = db.atom_interval(old["id"])
    assert closed["valid_to"] is not None
    assert closed["valid_to"] >= closed["valid_from"]
    assert db.atom_interval(new["id"])["valid_to"] is None

    # The interval stays closed at its first end, and a repeat is refused.
    first_end = closed["valid_to"]
    with pytest.raises(ValueError, match="already superseded"):
        db.supersede_fact(old["id"], new["id"], "interval")
    assert db.atom_interval(old["id"])["valid_to"] == first_end

    # The original fact and its proof are still there, unchanged.
    assert db.get_proof(old["id"])["verified"] is True


def test_supersession_cannot_precede_the_replacement():
    db = InfinityDB()
    old_log = db.add("I work at the clinic.", user_id="backdate", auto_supersede=False)
    new_log = db.add("I work at the hospital.", user_id="backdate", auto_supersede=False)
    old, new = atom_of(db, old_log), atom_of(db, new_log)
    db.conn.execute(
        "UPDATE l1_atoms SET valid_from = ? WHERE id = ?",
        (time.time() + 10 * DAY, new["id"]),
    )
    db.conn.commit()
    with pytest.raises(ValueError, match="replacement's validity"):
        db.supersede_fact(old["id"], new["id"], "backdate")
    assert db.atom_interval(old["id"])["valid_to"] is None


def test_typed_edges_are_recorded_and_readable_in_both_directions():
    db = InfinityDB()
    cause_log = db.add("The staging build failed on the worker pool.", user_id="edges")
    effect_log = db.add("The deploy was rolled back.", user_id="edges")
    cause, effect = atom_of(db, cause_log), atom_of(db, effect_log)

    db.link_facts(effect["id"], cause["id"], "caused_by", user_id="edges")
    db.link_facts(cause["id"], effect["id"], "part_of", user_id="edges")

    out = db.edges_of(effect["id"], user_id="edges")
    kinds = {(edge["relation"], edge["direction"]) for edge in out}
    assert ("caused_by", "out") in kinds
    assert ("part_of", "in") in kinds
    assert db.edges_of(cause["id"], relation="caused_by")[0]["other_id"] == effect["id"]

    with pytest.raises(ValueError, match="supersede_fact"):
        db.link_facts(cause["id"], effect["id"], "supersedes", user_id="edges")
    with pytest.raises(ValueError, match="relate to itself"):
        db.link_facts(cause["id"], cause["id"], "part_of", user_id="edges")
    with pytest.raises(ValueError, match="supplied user_id"):
        db.link_facts(cause["id"], effect["id"], "part_of", user_id="someone-else")

    # Attaching an edge never rewrites either proof.
    assert db.get_proof(cause["id"])["verified"] is True
    assert db.get_proof(effect["id"])["verified"] is True


def test_relation_expansion_is_opt_in_and_bounded():
    db = InfinityDB()
    procedure = db.add_procedure(
        "roll back a bad deploy", ["stop rollout", "revert image"], user_id="hop"
    )
    cause_log = db.add("The image tag was missing.", user_id="hop")
    cause = atom_of(db, cause_log)
    db.link_facts(procedure, cause["id"], "caused_by", user_id="hop")

    plain = db.recall("roll back a bad deploy", user_id="hop", n=3)
    expanded = db.recall("roll back a bad deploy", user_id="hop", n=3, expand_relations=True)

    plain_ids = {item["id"] for item in plain["results"]}
    expanded_ids = {item["id"] for item in expanded["results"]}
    assert cause["id"] not in plain_ids
    assert cause["id"] in expanded_ids
    # The procedure itself still ranks first: an expansion is additive, not a rerank.
    assert expanded["results"][0]["id"] == procedure


def test_procedure_roundtrip_lands_in_the_static_zone():
    db = InfinityDB()
    atom_id = db.add_procedure(
        "deploy the worker",
        ["run the tests", "build the bundle", "publish"],
        user_id="skills",
    )

    found = db.procedures("deploy", "skills")
    assert [item["atom_id"] for item in found] == [atom_id]
    assert found[0]["steps"] == ["run the tests", "build the bundle", "publish"]
    assert found[0]["success_count"] == 0
    assert db.procedures("unrelated topic", "skills") == []

    # A procedure is an ordinary atom: it carries a verifiable L6 proof.
    assert db.get_proof(atom_id)["verified"] is True

    layout = db.recall("deploy the worker", user_id="skills", layout="zones")
    assert atom_id in layout["zones"]["static"]
    assert layout["zones"]["volatile"] == []
    assert "run the tests" in layout["context"]
    assert layout["context"].index("run the tests") < len(layout["context"])


def test_add_procedure_validates_its_inputs():
    db = InfinityDB()
    with pytest.raises(ValueError, match="trigger_pattern"):
        db.add_procedure("   ", ["step"], user_id="skills")
    with pytest.raises(TypeError, match="list of strings"):
        db.add_procedure("do it", "just one string", user_id="skills")
    with pytest.raises(ValueError, match="between 1 and 20"):
        db.add_procedure("do it", [], user_id="skills")
    with pytest.raises(ValueError, match="empty entries"):
        db.add_procedure("do it", ["step", "  "], user_id="skills")


def test_reinforce_promotes_and_demotes_without_touching_proofs():
    db = InfinityDB()
    atom_id = db.add_procedure("triage a failing test", ["reproduce", "bisect"], user_id="learn")
    proof_before = db.get_proof(atom_id)

    promoted = db.reinforce(atom_id, True, user_id="learn")
    assert promoted["epistemic"] == "verified"
    assert promoted["success_count"] == 1
    assert db.atom_interval(atom_id)["epistemic"] == "verified"

    demoted = db.reinforce(atom_id, False, user_id="learn")
    assert demoted["epistemic"] == "inferred"
    # A failure is not a success: the count does not move.
    assert demoted["success_count"] == 1

    outcomes = db.conn.execute(
        "SELECT success, epistemic_after FROM l1_outcomes WHERE atom_id = ? ORDER BY id",
        (atom_id,),
    ).fetchall()
    assert [row["success"] for row in outcomes] == [1, 0]
    assert [row["epistemic_after"] for row in outcomes] == ["verified", "inferred"]

    proof_after = db.get_proof(atom_id)
    assert proof_after["verified"] is True
    assert proof_after["hash"] == proof_before["hash"]
    assert proof_after["raw_snippet"] == proof_before["raw_snippet"]

    with pytest.raises(TypeError, match="boolean"):
        db.reinforce(atom_id, "yes", user_id="learn")
    with pytest.raises(ValueError, match="atom not found"):
        db.reinforce("L1_missing", True)
    with pytest.raises(ValueError, match="supplied user_id"):
        db.reinforce(atom_id, True, user_id="someone-else")


def test_inferred_atoms_decay_faster_than_asserted_ones():
    db = InfinityDB()
    long_ago = time.time() - 200 * DAY
    asserted_log = db.add(
        "I prefer Zyxwv for long-term storage.", user_id="decay", ts=long_ago
    )
    inferred_log = db.add(
        "Use Zyxwv when exporting archives.", user_id="decay", ts=long_ago
    )
    asserted = atom_of(db, asserted_log)
    inferred = atom_of(db, inferred_log)
    assert asserted["epistemic"] == "asserted"

    db.reinforce(inferred["id"], False)

    results = {
        item["id"]: item
        for item in db.recall("Zyxwv", user_id="decay", n=5)["results"]
        if item["id"] in {asserted["id"], inferred["id"]}
    }
    assert set(results) == {asserted["id"], inferred["id"]}
    assert results[inferred["id"]]["epistemic"] == "inferred"
    assert results[inferred["id"]]["retention"] < results[asserted["id"]]["retention"]


def test_existing_database_migrates_in_place(tmp_path):
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE l1_atom_relations (
            old_atom_id TEXT NOT NULL,
            new_atom_id TEXT NOT NULL,
            user_id     TEXT NOT NULL,
            relation    TEXT NOT NULL CHECK (relation = 'supersedes'),
            created_at  REAL NOT NULL,
            PRIMARY KEY (old_atom_id, new_atom_id),
            CHECK (old_atom_id <> new_atom_id)
        );
        """
    )
    legacy.close()

    db = InfinityDB(str(path))
    columns = {row["name"] for row in db.conn.execute("PRAGMA table_info(l1_atoms)")}
    assert {"valid_from", "valid_to", "recorded_at", "epistemic"} <= columns
    relation_sql = db.conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='l1_atom_relations'"
    ).fetchone()["sql"]
    assert "caused_by" in relation_sql

    # The widened CHECK accepts the new kinds, and a second open is a no-op.
    left = db.add("The cache was cold.", user_id="migrate")
    right = db.add("The first query was slow.", user_id="migrate")
    db.link_facts(
        atom_of(db, right)["id"], atom_of(db, left)["id"], "caused_by", user_id="migrate"
    )
    db.conn.close()

    reopened = InfinityDB(str(path))
    assert reopened.edges_of(atom_of(reopened, left)["id"], relation="caused_by")
    assert reopened.atom_interval(atom_of(reopened, left)["id"])["epistemic"] == "asserted"
