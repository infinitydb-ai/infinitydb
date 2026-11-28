"""Tests for the Tier 1 budget router, three-zone layout and warm caches."""
from __future__ import annotations

import pytest

from infinitydb import InfinityDB
from infinitydb.core.budget import CLASS_BUDGETS, classify_query
from infinitydb.core.layout import build_context, order_by_zone, zone_of

T0 = 1_700_000_000.0
DAY = 86_400.0


def _db() -> InfinityDB:
    return InfinityDB(":memory:")


# ---------------------------------------------------------------------------
# Budget policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Where do I live?", "factual"),
        ("What is my daughter's name?", "factual"),
        ("What kind of coffee do I prefer?", "preference"),
        ("When did I move to Lisbon?", "temporal"),
        ("How many times did I visit the clinic?", "multi_session"),
        ("How do I configure the deployment workflow?", "procedural"),
        ("What did we decide over the years about pricing?", "multi_session"),
    ],
)
def test_classify_query(query: str, expected: str) -> None:
    decision = classify_query(query)
    assert decision.query_class == expected
    assert decision.budget_tokens == CLASS_BUDGETS[expected]


def test_classifier_is_deterministic_and_word_bounded() -> None:
    first = classify_query("When did I move?")
    second = classify_query("When did I move?")
    assert (first.query_class, first.budget_tokens, first.matched) == (
        second.query_class,
        second.budget_tokens,
        second.matched,
    )
    # "installed" must not be read as the procedural "install".
    assert classify_query("Which editor have I installed?").query_class == "factual"


def test_budget_policy_packs_to_the_class_envelope() -> None:
    db = _db()
    for index in range(40):
        db.add(
            f"I prefer widget{index} for the deployment workflow.",
            user_id="u",
            session_id=f"s{index}",
            ts=T0 + index * DAY,
        )

    factual = db.recall(
        "Where do I live?", n=20, user_id="u", budget_policy=True,
        reinforce=False, include_policies=False,
    )
    procedural = db.recall(
        "How do I configure the deployment workflow?", n=20, user_id="u",
        budget_policy=True, reinforce=False, include_policies=False,
    )

    assert factual["budget"]["query_class"] == "factual"
    assert factual["budget"]["budget_tokens"] == 250
    assert procedural["budget"]["query_class"] == "procedural"
    assert procedural["budget"]["budget_tokens"] == 800
    words = sum(len(item["fact"].split()) for item in factual["results"])
    assert words <= 250, "the factual envelope must actually bound the context"
    procedural_words = sum(
        len(item["fact"].split()) for item in procedural["results"]
    )
    assert procedural["results"], "the procedural arm must retrieve something"
    assert procedural_words <= 800


def test_budget_policy_cannot_be_combined_with_a_fixed_budget() -> None:
    db = _db()
    with pytest.raises(ValueError):
        db.recall("hi", user_id="u", budget_tokens=600, budget_policy=True)
    with pytest.raises(TypeError):
        db.recall("hi", user_id="u", budget_policy="yes")
    with pytest.raises(ValueError):
        db.recall("hi", user_id="u", layout="sideways")


def test_fixed_budget_and_ranked_layout_are_unchanged() -> None:
    db = _db()
    db.add("I live in Lisbon.", user_id="u", ts=T0)
    result = db.recall("where do I live", n=5, user_id="u", budget_tokens=600,
                       reinforce=False, include_policies=False)
    assert result["budget"] is None
    assert result["context"] is None
    assert result["results"], "the default path still returns ranked memories"


# ---------------------------------------------------------------------------
# Three-zone layout
# ---------------------------------------------------------------------------


def test_zone_assignment() -> None:
    assert zone_of({"category": "identity"}) == "static"
    assert zone_of({"category": "utterance", "semantic": True}) == "static"
    assert zone_of({"category": "fact"}) == "semantic"
    assert zone_of({"category": "utterance"}) == "volatile"
    assert zone_of({}) == "volatile"


def test_layout_order_is_independent_of_input_order() -> None:
    items = [
        {"id": "c", "category": "utterance", "fact": "User: hi", "ts": T0 + 2},
        {"id": "a", "category": "identity", "fact": "I am Maria", "ts": T0},
        {"id": "b", "category": "fact", "fact": "Maria works at Acme", "ts": T0 + 1},
    ]
    forward = build_context(items)
    backward = build_context(list(reversed(items)))

    assert forward["text"] == backward["text"]
    assert forward["prefix_hash"] == backward["prefix_hash"]
    assert [item["id"] for item in order_by_zone(items)] == ["a", "b", "c"]
    assert forward["zones"] == {"static": ["a"], "semantic": ["b"], "volatile": ["c"]}


def test_prefix_stays_byte_stable_when_a_volatile_turn_arrives() -> None:
    stable = [
        {"id": "a", "category": "identity", "fact": "I am Maria", "ts": T0},
        {"id": "b", "category": "fact", "fact": "Maria works at Acme", "ts": T0 + 1},
    ]
    before = build_context(stable)
    after = build_context(
        stable + [{"id": "z", "category": "utterance", "fact": "User: hello", "ts": T0 + 9}]
    )

    assert before["prefix_hash"] == after["prefix_hash"]
    assert after["text"].startswith(before["text"])
    assert after["counts"] == {"static": 1, "semantic": 1, "volatile": 1}


def test_recall_layout_zones_returns_context_and_reorders() -> None:
    db = _db()
    db.add("I am Maria.", user_id="u", session_id="s1", ts=T0)
    db.add("I live in Lisbon.", user_id="u", session_id="s1", ts=T0 + 1)

    ranked = db.recall("Maria", n=5, user_id="u", reinforce=False, include_policies=False)
    zoned = db.recall(
        "Maria", n=5, user_id="u", reinforce=False, include_policies=False, layout="zones"
    )

    assert zoned["zones"]["static"] == [
        item["id"] for item in zoned["results"] if zone_of(item) == "static"
    ]
    assert zoned["context"] and "## static" in zoned["context"]
    assert zoned["zone_prefix_hash"]
    assert [item["id"] for item in zoned["results"]] == [
        item["id"] for item in order_by_zone(ranked["results"])
    ]


# ---------------------------------------------------------------------------
# Warm caches
# ---------------------------------------------------------------------------


def test_warm_caches_do_not_change_results() -> None:
    db = _db()
    for index in range(6):
        db.add(
            f"Caroline: I visited the clinic on day {index}.",
            user_id="u",
            session_id=f"s{index}",
            ts=T0 + index * DAY,
        )

    first = db.recall("clinic visit", n=5, user_id="u", reinforce=False,
                      include_policies=False)
    cached = db.recall("clinic visit", n=5, user_id="u", reinforce=False,
                       include_policies=False)

    assert [item["id"] for item in first["results"]] == [
        item["id"] for item in cached["results"]
    ]
    assert db._window_stats_cache and db._window_df_cache


def test_a_write_invalidates_the_warm_caches() -> None:
    db = _db()
    db.add("Caroline: I visited the clinic.", user_id="u", session_id="s1", ts=T0)
    db.recall("clinic", n=5, user_id="u", reinforce=False, include_policies=False)
    assert db._window_stats_cache

    db.add("Caroline: I visited the clinic again.", user_id="u", session_id="s2",
           ts=T0 + DAY)

    assert db._window_stats_cache == {}
    assert db._window_df_cache == {}
    found = db.recall("clinic again", n=5, user_id="u", reinforce=False,
                      include_policies=False)
    assert any("again" in item["fact"] for item in found["results"])
