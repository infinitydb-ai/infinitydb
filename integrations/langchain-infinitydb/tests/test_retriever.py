"""Retriever behaviour against a populated engine."""

from __future__ import annotations

import pytest

from infinitydb import InfinityDB
from langchain_infinitydb import InfinityDBRetriever


@pytest.fixture()
def db(tmp_path):
    engine = InfinityDB(str(tmp_path / "memory.db"))
    engine.add(
        "User: I manage cloud infrastructure in Frankfurt and we use Terraform and Go.",
        user_id="u1",
    )
    engine.add(
        "User: The policy changed today, legacy workloads move to Kubernetes and Rust.",
        user_id="u1",
    )
    engine.add("User: I prefer morning calls before 10am.", user_id="other")
    yield engine
    engine.close()


def test_invoke_returns_documents_with_atom_ids(db):
    retriever = InfinityDBRetriever(db=db, user_id="u1", k=5)
    documents = retriever.invoke("which cloud tools do we use")

    assert documents, "recall must return at least one document for a stored fact"
    assert all(document.page_content for document in documents)
    assert all(document.metadata["atom_id"].startswith("L1_") for document in documents)


def test_recall_never_crosses_users(db):
    retriever = InfinityDBRetriever(db=db, user_id="u1", k=10)
    text = " ".join(document.page_content for document in retriever.invoke("morning calls"))

    assert "morning calls" not in text, "another user's fact leaked into recall"


def test_k_caps_the_document_count(db):
    retriever = InfinityDBRetriever(db=db, user_id="u1", k=1)
    assert len(retriever.invoke("cloud infrastructure terraform kubernetes")) == 1


def test_score_threshold_filters_hits(db):
    permissive = InfinityDBRetriever(db=db, user_id="u1", k=10, score_threshold=0.0)
    strict = InfinityDBRetriever(db=db, user_id="u1", k=10, score_threshold=2.0)

    assert permissive.invoke("cloud tools").__len__() >= 0
    assert strict.invoke("cloud tools") == []


def test_proof_is_attached_and_verifies(db):
    retriever = InfinityDBRetriever(db=db, user_id="u1", k=1, include_proof=True)
    document = retriever.invoke("which cloud tools do we use")[0]

    proof = document.metadata["proof"]
    assert proof["atom_id"] == document.metadata["atom_id"]
    assert proof["verified"] is True, "the attached provenance must verify against L0"


def test_abstention_empties_the_result_when_asked(db):
    empty_scope = InfinityDBRetriever(
        db=db, user_id="nobody-here", respect_abstention=True
    )
    # An empty scope has nothing to score, so the engine recommends abstaining.
    assert db.recall("anything at all", user_id="nobody-here")["abstain_recommended"] is True
    assert empty_scope.invoke("anything at all") == []


def test_abstention_does_not_empty_a_scope_that_has_answers(db):
    answered = InfinityDBRetriever(db=db, user_id="u1", k=3, respect_abstention=True)
    documents = answered.invoke("which cloud tools do we use")

    assert documents, "a scope with a scored hit must still answer when abstention is on"


def test_run_is_deterministic(db):
    retriever = InfinityDBRetriever(db=db, user_id="u1", k=3)
    first = [document.metadata["atom_id"] for document in retriever.invoke("cloud tools")]
    second = [document.metadata["atom_id"] for document in retriever.invoke("cloud tools")]

    assert first == second
