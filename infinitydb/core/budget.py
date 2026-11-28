"""Deterministic budget policy for ``recall(budget_policy=True)``.

The engine has always accepted a fixed ``budget_tokens``, which forces the
caller to pick one number for every kind of question. This module replaces that
constant with a lookup: classify the question, then hand the packer the envelope
that class has been measured at.

Classification is a phrase table, not a model. It is deterministic (same query,
same answer), inspectable, and testable, and it adds no dependency and no
network call. The failure mode is honest: a question that matches no phrase is
``factual`` and gets the smallest budget, which is why the policy has to be
measured rather than assumed.

Budgets are the ones the sprint specified — factual 250, preference 400,
multi_session 800 — with temporal and procedural at 500 and 800 because both
have to carry enough turns to satisfy a multi-hop or step-by-step answer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Envelope per class, in the caller's token unit (words by default).
CLASS_BUDGETS: dict[str, int] = {
    "multi_session": 800,
    "procedural": 800,
    "temporal": 500,
    "preference": 400,
    "factual": 250,
}

# Order matters: a question can match several tables ("how many times did I go
# before?"), and the earlier class wins. Multi-session first because it is the
# only class that needs the widest envelope; procedural before temporal so
# "how do I" is not read as "when".
_PHRASE_TABLE: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "multi_session",
        (
            "across sessions",
            "over time",
            "over the years",
            "all our conversations",
            "how many times",
            "how often",
            "every time",
            "throughout",
            "since we",
            "timeline",
            "history",
            "used to",
        ),
    ),
    (
        "procedural",
        (
            "how do i",
            "how can i",
            "how to",
            "steps",
            "step by step",
            "process",
            "workflow",
            "procedure",
            "configure",
            "set up",
            "setup",
            "install",
            "deploy",
            "runbook",
            "recipe",
        ),
    ),
    (
        "temporal",
        (
            "when",
            "what date",
            "how long",
            "before",
            "after",
            "first",
            "latest",
            "most recent",
            "earlier",
            "ago",
            "which year",
            "how many days",
        ),
    ),
    (
        "preference",
        (
            "prefer",
            "preference",
            "favorite",
            "favourite",
            "like",
            "love",
            "style",
            "taste",
            "rather",
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    """The class a question fell into and the budget that class buys."""

    query_class: str
    budget_tokens: int
    matched: tuple[str, ...] = ()


def classify_query(query: str) -> BudgetDecision:
    """Deterministically map a question onto a budget envelope.

    Word-boundary matching, not substring: ``installed`` must not match
    ``install`` and turn a factual lookup into an 800-token procedural one.
    """
    lowered = (query or "").lower()
    for query_class, phrases in _PHRASE_TABLE:
        matched = tuple(
            phrase
            for phrase in phrases
            if re.search(rf"\b{re.escape(phrase)}\b", lowered)
        )
        if matched:
            return BudgetDecision(
                query_class=query_class,
                budget_tokens=CLASS_BUDGETS[query_class],
                matched=matched,
            )
    return BudgetDecision(query_class="factual", budget_tokens=CLASS_BUDGETS["factual"])
