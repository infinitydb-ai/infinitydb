"""Deterministic consolidation helpers for the L1 atom layer (Tier 3).

Consolidation is the maintenance pass that turns "everything ever said" into
"what is still true, and how many times it was said". It is deliberately
model-free: grouping is exact normalised-text matching (or a typed edge when
the atom has one), evidence is counted from L0 provenance, and promotion and
archival are threshold rules. A pass is a pure function of the atoms in the
store, so running it twice changes nothing the second time.

What this module does **not** do, on purpose: merge paraphrases. Deciding that
"I reside in Paris" and "I live in Paris" are one fact needs an embedder or an
LLM, and both are banned from the write path (``dependencies = []``, zero
model calls). The grouping key is therefore exact after normalisation, and the
measured duplicate rate is honestly low on dialogue corpora.
"""
from __future__ import annotations

import math
import re

# Defaults for promotion and cold archival. They are parameters of
# ``InfinityDB.consolidate`` rather than constants of the algorithm, because a
# caller with a different latency/recall trade-off should be able to move them.
DEFAULT_MIN_EVIDENCE = 3
DEFAULT_MIN_SESSIONS = 3
DEFAULT_TAU = 0.05

# A semantic (promoted) memory decays this much more slowly than a single
# mention. Applied to the stability term in ``recall``'s L5 retention, so it
# changes ordering only once consolidation has promoted something.
SEMANTIC_STABILITY_MULTIPLIER = 3.0

_PUNCTUATION = re.compile(r"[^a-z0-9' ]+")
_WHITESPACE = re.compile(r"\s+")


def normalise_object(text: str) -> str:
    """Lowercase, strip punctuation and collapse whitespace.

    This is the whole duplicate-detection rule: "I love hiking." and
    "i love   hiking" collide, "I love hiking" and "I enjoy hiking" do not.
    """
    lowered = (text or "").lower().replace("\u2019", "'").replace("\u2018", "'")
    return _WHITESPACE.sub(" ", _PUNCTUATION.sub(" ", lowered)).strip()


def consolidation_key(
    *,
    user_id: str,
    category: str | None,
    fact: str,
    subject: str | None = None,
    predicate: str | None = None,
    object_val: str | None = None,
) -> tuple[str, ...]:
    """The group an atom belongs to, scoped to one user.

    A typed edge is the better key when the atom has one: ``(subject,
    predicate, object)`` says *what* is being asserted, while the raw fact text
    also carries the phrasing. Without an edge, the category plays the
    predicate's role and the normalised fact is the object.
    """
    if subject and predicate and object_val:
        return (
            user_id,
            "edge",
            subject.strip().lower(),
            predicate.strip().lower(),
            normalise_object(object_val),
        )
    return (user_id, "fact", (category or "").strip().lower(), normalise_object(fact))


def stability_days(
    importance: float,
    access_count: int,
    *,
    semantic: bool = False,
    semantic_multiplier: float = SEMANTIC_STABILITY_MULTIPLIER,
) -> float:
    """L5 stability, in days, for one atom.

    Identical to the term ``recall`` has always used, with one addition: a
    promoted memory gets its stability multiplied, so it decays more slowly.
    ``semantic=False`` reproduces the pre-consolidation number exactly.
    """
    base = 30.0 * (1.0 + float(importance) * 2.0 + math.log1p(max(0, int(access_count))))
    return base * semantic_multiplier if semantic else base


def decay_value(delta_seconds: float, stability: float) -> float:
    """Ebbinghaus decay in [0, 1], matching ``core/forgetting.py``.

    This is the term cold archival tests against ``tau``. Note that the
    *retention floor* recall reports is ``0.5 + 0.5 * decay``, which never falls
    below 0.5 — so archival cannot key on it without archiving everything or
    nothing. It keys on the decay component instead.
    """
    days = max(0.0, float(delta_seconds)) / 86400.0
    return math.exp(-days / max(float(stability), 0.1))


def is_archival_candidate(
    *,
    evidence_count: int,
    semantic: bool,
    decay: float,
    tau: float,
) -> bool:
    """A single-mention, unpromoted memory whose decay has fallen below ``tau``.

    Multi-mention memories are never archived: they are exactly the ones the
    store has evidence for, and losing them would be losing the point of
    consolidation.
    """
    return int(evidence_count) == 1 and not semantic and float(decay) < float(tau)
