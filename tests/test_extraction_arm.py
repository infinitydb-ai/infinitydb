"""The extraction arm's plumbing, exercised without a key or a network call.

The measured arm needs a provider key; everything the measurement depends on —
cached extraction, two stores ingested identically, paired scoring, McNemar,
the gate — must be checkable without one, or a failing harness is discovered
during a paid run.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "benchmarks"))

from extraction_arm import (
    COVERAGE_THRESHOLD,
    GATE_POINTS,
    ExtractionCache,
    coverage_hit,
    evidence_hit,
    fuse_units,
    ingest,
    ingest_facts,
    main,
    mcnemar_exact,
    stub_extractor,
    turn_texts,
)

from infinitydb import InfinityDB


def _dataset() -> list[dict]:
    return [
        {
            "sample_id": "conv-0",
            "conversation": {
                "session_1_date_time": "",
                "session_1": [
                    {"speaker": "Caroline", "dia_id": "D1:1", "text": "Hello there."},
                    {
                        "speaker": "Caroline",
                        "dia_id": "D1:2",
                        "text": "I work at a veterinary clinic in Bristol.",
                    },
                    {
                        "speaker": "Melanie",
                        "dia_id": "D1:3",
                        "text": "I paint watercolours on Sundays.",
                    },
                ],
            },
            "qa": [
                {
                    "question": "Where does Caroline work?",
                    "answer": "a veterinary clinic in Bristol",
                    "category": 1,
                    "evidence": ["D1:2"],
                },
                {
                    "question": "What does Melanie paint?",
                    "answer": "watercolours",
                    "category": 1,
                    "evidence": ["D1:3"],
                },
                {
                    "question": "Unanswerable probe",
                    "answer": "nothing",
                    "category": 5,
                    "evidence": ["D1:1"],
                },
            ],
        }
    ]


def _write_dataset(tmp_path: Path) -> Path:
    path = tmp_path / "locomo_tiny.json"
    path.write_text(json.dumps(_dataset()), encoding="utf-8")
    return path


def test_the_cache_pays_for_each_unique_turn_once(tmp_path: Path) -> None:
    calls: list[str] = []

    def counted(text: str):
        calls.append(text)
        return stub_extractor(text)

    cache_path = tmp_path / "cache.jsonl"
    cache = ExtractionCache(cache_path, "stub")
    cache.get_or_extract("Caroline: I work in Bristol", counted)
    cache.get_or_extract("Caroline: I work in Bristol", counted)
    cache.get_or_extract("Melanie: I paint on Sundays", counted)
    assert len(calls) == 2
    assert cache.calls == 2 and cache.cache_hits == 1
    assert cache_path.exists()

    # A fresh process reads the cache instead of paying again.
    again = ExtractionCache(cache_path, "stub")
    again.get_or_extract("Caroline: I work in Bristol", counted)
    assert len(calls) == 2
    assert again.calls == 0 and again.cache_hits == 1

    # A different model must never reuse another model's facts.
    other = ExtractionCache(cache_path, "other-model|v1")
    other.get_or_extract("Caroline: I work in Bristol", counted)
    assert len(calls) == 3


def test_a_throttled_turn_is_never_cached_as_an_empty_fact(tmp_path: Path) -> None:
    """A 429 must not become "this turn had no memory" in later scores."""
    attempts: list[int] = []

    def always_429(text: str):
        attempts.append(1)
        raise RuntimeError("extraction request failed with HTTP 429: slow down")

    cache_path = tmp_path / "cache.jsonl"
    cache = ExtractionCache(cache_path, "stub")
    cache.retries = 1
    with pytest.raises(RuntimeError, match="429"):
        cache.get_or_extract("Caroline: hello", always_429)
    assert cache.errors == 1
    assert not cache_path.exists() or cache_path.read_text() == ""
    assert len(attempts) == 2

    # The turn is still pending, so a later run pays for it and gets a real answer.
    facts = cache.get_or_extract("Caroline: hello", stub_extractor)
    assert facts and facts[0]["fact"].startswith("Caroline")


def test_the_hybrid_arm_adds_fact_windows_and_the_lexical_arm_does_not() -> None:
    sample = _dataset()[0]
    lexical = InfinityDB(db_path=":memory:")
    hybrid = InfinityDB(db_path=":memory:")

    stats_l = ingest(lexical, sample, "u", None, None)
    stats_h = ingest(hybrid, sample, "u", stub_extractor, None)

    assert stats_l["atoms"]["fact_windows"] == 0
    assert stats_h["atoms"]["fact_windows"] > 0
    assert stats_h["atoms"]["fact"] >= 2
    # Both arms keep every verbatim turn: extraction adds, it does not replace.
    assert stats_h["atoms"]["turn"] == stats_l["atoms"]["turn"] == 3


def test_a_partial_cache_never_calls_the_api_during_ingest(tmp_path: Path) -> None:
    """Ingest must be restricted to extracted turns, not walk past them."""
    sample = _dataset()[0]
    cache = ExtractionCache(tmp_path / "cache.jsonl", "stub")
    keep = ["Caroline: Hello there.", "Melanie: I paint watercolours on Sundays."]
    cache.warm(keep, stub_extractor, 2)

    called: list[str] = []

    def must_not_be_called(text: str):
        called.append(text)
        raise AssertionError("ingest called the extractor for an uncached turn")

    hybrid = InfinityDB(db_path=":memory:")
    stats = ingest(
        hybrid,
        sample,
        "u",
        cache.as_extractor(must_not_be_called),
        None,
        frozenset(keep),
    )
    assert called == []
    assert stats["turns"] == 2
    assert stats["atoms"]["fact_windows"] == 2


def test_a_fact_promotes_its_turn_into_the_top_k() -> None:
    """The point of the fusion arm: a fact is a *route* to its turn."""
    turns = [f"Speaker: turn {i}" for i in range(12)]
    fused = fuse_units(turns[:10], ["fact bundle thirteen"], [("fact bundle thirteen", "Speaker: turn 11")], 10)

    assert "Speaker: turn 11" in fused
    assert len(fused) == 10


def test_fusion_never_returns_the_fact_text_itself() -> None:
    """Evidence is a substring of the verbatim turn, so facts must arrive as turns."""
    fused = fuse_units(
        ["Speaker: The trip was in June."],
        ["User travelled in June"],
        [("User travelled in June", "Speaker: The trip was in June.")],
        10,
    )
    assert "User travelled in June" not in fused
    assert "Speaker: The trip was in June." in fused


def test_fusion_does_not_spend_a_slot_on_a_turn_it_already_returned() -> None:
    chunk = "Speaker: alpha\nSpeaker: beta"
    fused = fuse_units([chunk], ["facts about beta"], [("facts about beta", "Speaker: beta")], 10)
    assert fused == [chunk]


def test_fusion_ignores_a_fact_that_maps_to_no_known_turn() -> None:
    fused = fuse_units(
        ["Speaker: alpha"],
        ["a chunk no bundle produced"],
        [("some other bundle", "Speaker: beta")],
        10,
    )
    assert fused == ["Speaker: alpha"]


def test_fusion_orders_by_the_fused_score() -> None:
    fused = fuse_units(
        ["Speaker: first", "Speaker: second"],
        ["facts about first"],
        [("facts about first", "Speaker: first")],
        2,
    )
    assert fused[0] == "Speaker: first"


def test_the_fact_channel_indexes_one_document_per_turn(tmp_path: Path) -> None:
    sample = _dataset()[0]
    cache = ExtractionCache(tmp_path / "cache.jsonl", "stub")
    keep = ["Caroline: Hello there.", "Melanie: I paint watercolours on Sundays."]
    cache.warm(keep, stub_extractor, 2)

    facts_only = InfinityDB(db_path=":memory:")
    stats, bundles = ingest_facts(facts_only, sample, "u", cache, None, frozenset(keep))

    assert stats == {"facts": 2, "documents": 2}
    assert [turn for _bundle, turn in bundles] == keep


def test_turn_texts_deduplicate_in_corpus_order() -> None:
    texts = turn_texts(_dataset() * 2)
    assert texts == [
        "Caroline: Hello there.",
        "Caroline: I work at a veterinary clinic in Bristol.",
        "Melanie: I paint watercolours on Sundays.",
    ]


def test_mcnemar_matches_the_hand_computed_value() -> None:
    # 10 gains / 2 losses over 12 discordant pairs: 2*(1+12+66)/2^12 = 0.03857
    assert mcnemar_exact(10, 2) == pytest.approx(0.03857, abs=1e-5)
    assert mcnemar_exact(0, 0) == 1.0
    assert mcnemar_exact(3, 3) == 1.0


def test_evidence_scoring_ignores_questions_without_gold_text() -> None:
    sample = _dataset()[0]
    qa = sample["qa"][0]
    gold = "Caroline: I work at a veterinary clinic in Bristol"
    assert evidence_hit(sample, qa, [gold]) is True
    assert evidence_hit(sample, qa, ["Melanie paints watercolours"]) is False
    missing = dict(qa, evidence=["D9:9"])
    assert evidence_hit(sample, missing, ["anything"]) is None


def test_coverage_credits_a_paraphrase_the_substring_test_cannot() -> None:
    sample = _dataset()[0]
    qa = sample["qa"][0]
    paraphrase = "Caroline works at a veterinary clinic in Bristol"
    # The published substring metric is blind to this on purpose.
    assert evidence_hit(sample, qa, [paraphrase]) is False
    # The secondary metric credits it, which is why both are reported.
    assert coverage_hit(sample, qa, [paraphrase]) is True
    assert coverage_hit(sample, qa, ["Caroline likes tea"]) is False


def test_the_harness_refuses_a_hosted_arm_without_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "--extractor",
                "groq",
                "--dataset",
                str(_write_dataset(tmp_path)),
                "--cache",
                str(tmp_path / "c.jsonl"),
            ]
        )
    assert "GROQ_API_KEY" in str(excinfo.value)
    assert "Settings" in str(excinfo.value)


def test_a_stub_run_produces_a_labelled_report(tmp_path: Path) -> None:
    output = tmp_path / "report.json"
    exit_code = main(
        [
            "--extractor",
            "stub",
            "--dataset",
            str(_write_dataset(tmp_path)),
            "--cache",
            str(tmp_path / "c.jsonl"),
            "--output",
            str(output),
        ]
    )
    assert exit_code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["schema"] == "infinitydb-extraction-arm/1"
    assert report["dataset_sha256"]
    # A stub result must never be quotable as a measurement.
    assert report["extractor"]["measured"] is False
    assert "plumbing only" in report["extractor"]["label"]
    assert report["questions"] == 2
    assert report["gate"]["required_points"] == GATE_POINTS
    assert report["arms"]["hybrid"]["evidence_recall_at_k"] > 0
    assert report["questions_with_coverage"] == report["questions"]
    assert report["coverage_threshold"] == COVERAGE_THRESHOLD
    assert report["cost"]["calls"] >= 1
    assert len(report["dataset_sha256"]) == 64
