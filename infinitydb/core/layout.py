"""Deterministic three-zone context layout for prompt-cache reuse.

Prompt caches (Anthropic prefix caching, OpenAI automatic caching, vLLM prefix
caching) key on the exact byte prefix of the request. A context assembled in
relevance order is stable only while the ranking is stable, so the shared prefix
breaks whenever one memory's score moves. Assembling the same memories in three
zones instead — slow-changing facts, then the semantic layer, then today's
volatile turns — keeps the prefix byte-identical across turns as long as those
first two zones did not change, which is the property a cache can actually use.

This module is a formatter. It does not retrieve, rank or summarise: it takes
the results ``recall`` already returned and emits them in a stable order, plus a
``prefix_hash`` over the two stable zones so a caller can tell, without diffing
the prompt, whether the cacheable prefix moved.

Ordering inside a zone is by ``(category, event time, id)`` — deliberately not by
score. That is the trade: the caller loses "best first" and gains a prefix that
does not move.
"""
from __future__ import annotations

import hashlib
from typing import Any

ZONE_ORDER: tuple[str, ...] = ("static", "semantic", "volatile")

# Slow-changing, per-user truths. These are the memories that belong in the
# always-cached prefix: identity, role, employer, explicit constraints and
# standing preferences.
STATIC_CATEGORIES = frozenset(
    {
        "identity",
        "role",
        "employer",
        "budget",
        "constraint",
        "goal",
        "preference",
        "dislike",
        "policy",
        # A procedure is a skill, not a fact about today: it belongs in the
        # cached prefix with the other slow-changing truths.
        "procedure",
    }
)

# The semantic layer: extracted facts, events and relations that change more
# often than the core but far less often than a turn.
SEMANTIC_CATEGORIES = frozenset(
    {"fact", "event", "profile", "relation", "location", "utterance_fact"}
)


def zone_of(item: dict[str, Any]) -> str:
    """Which zone one recalled memory belongs to."""
    category = str(item.get("category") or "").lower()
    if item.get("semantic") or category in STATIC_CATEGORIES:
        return "static"
    if category in SEMANTIC_CATEGORIES:
        return "semantic"
    return "volatile"


def _stable_key(item: dict[str, Any]) -> tuple[str, float, str]:
    try:
        ts = float(item.get("ts") or 0.0)
    except (TypeError, ValueError):
        ts = 0.0
    return (str(item.get("category") or ""), ts, str(item.get("id") or ""))


def build_context(
    results: list[dict[str, Any]], *, markers: bool = True
) -> dict[str, Any]:
    """Render recalled memories in three zones, with a stable prefix hash.

    Returns ``text`` (the assembled context), ``zones`` (ids per zone),
    ``counts``, and ``prefix_hash`` — a SHA-256 over the static and semantic
    zones only, so it is unchanged when a new volatile turn is appended.
    """
    buckets: dict[str, list[dict[str, Any]]] = {zone: [] for zone in ZONE_ORDER}
    for item in results:
        buckets[zone_of(item)].append(item)
    for zone in ZONE_ORDER:
        buckets[zone].sort(key=_stable_key)

    lines: list[str] = []
    zones: dict[str, list[str]] = {}
    for zone in ZONE_ORDER:
        items = buckets[zone]
        zones[zone] = [str(item.get("id") or "") for item in items]
        if not items:
            continue
        if markers:
            lines.append(f"## {zone}")
        lines.extend(str(item.get("fact") or "") for item in items)

    stable_text = "\n".join(
        "\n".join(str(item.get("fact") or "") for item in buckets[zone])
        for zone in ("static", "semantic")
    )
    return {
        "text": "\n".join(lines),
        "zones": zones,
        "counts": {zone: len(buckets[zone]) for zone in ZONE_ORDER},
        "prefix_hash": hashlib.sha256(stable_text.encode("utf-8")).hexdigest()[:16],
    }


def order_by_zone(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same three-zone order as ``build_context``, as a list."""
    buckets: dict[str, list[dict[str, Any]]] = {zone: [] for zone in ZONE_ORDER}
    for item in results:
        buckets[zone_of(item)].append(item)
    ordered: list[dict[str, Any]] = []
    for zone in ZONE_ORDER:
        ordered.extend(sorted(buckets[zone], key=_stable_key))
    return ordered
