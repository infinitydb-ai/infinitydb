"""L5 retention policy: declarative, previewable forgetting.

Consolidation answers *what should stop being ranked*; retention answers *what
must not be kept at all*. They are different decisions and this module only
makes the second one, as data:

    {"rules": [
      {"name": "health-30d",  "category": "health",  "older_than_days": 30},
      {"name": "inferred-90d", "epistemic": "inferred", "older_than_days": 90},
      {"name": "keep-verified", "action": "keep", "epistemic": "verified"}
    ]}

A rule either **purges** (destructive, journalled) or **keeps** (an exemption
that wins over any later rule). Nothing here deletes anything by itself: the
engine's ``retain()`` evaluates these rules against atoms and only writes when
the caller passes ``dry_run=False``.

The guards are deliberately conservative, because a retention bug is a data
loss bug:

* a ``verified`` atom is not purged unless the rule says ``include_verified``;
* an atom that was ever superseded is not purged unless the rule says
  ``include_superseded``, because deleting it destroys ``as_of`` history;
* every field name is checked, so a typo in a policy file fails loudly instead
  of silently matching everything or nothing.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

ACTIONS = ("purge", "keep")

#: Every key a rule may carry. Anything else is a typo and is rejected.
RULE_KEYS = frozenset(
    {
        "name",
        "action",
        "category",
        "epistemic",
        "older_than_days",
        "newer_than_days",
        "importance_below",
        "single_mention_only",
        "include_verified",
        "include_superseded",
    }
)


class RetentionPolicyError(ValueError):
    """A policy file that would delete the wrong rows."""


@dataclass(frozen=True)
class RetentionRule:
    """One named rule. ``action="keep"`` is an exemption, not a selection.

    ``older_than_days`` and ``newer_than_days`` bound the atom's *event* time
    (``l1_atoms.ts``), which is the same clock recall's decay uses, so a
    backdated import ages exactly as the rest of the engine says it did.
    """

    name: str
    action: str = "purge"
    category: str | None = None
    epistemic: str | None = None
    older_than_days: float | None = None
    newer_than_days: float | None = None
    importance_below: float | None = None
    single_mention_only: bool = False
    include_verified: bool = False
    include_superseded: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise RetentionPolicyError("rule name must be a non-empty string")
        if self.action not in ACTIONS:
            raise RetentionPolicyError(
                f"rule {self.name!r}: action must be one of {', '.join(ACTIONS)}"
            )
        for field_name in ("category", "epistemic"):
            value = getattr(self, field_name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise RetentionPolicyError(
                    f"rule {self.name!r}: {field_name} must be a non-empty string or null"
                )
        for field_name in ("older_than_days", "newer_than_days", "importance_below"):
            value = getattr(self, field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise RetentionPolicyError(
                    f"rule {self.name!r}: {field_name} must be a number or null"
                )
            if not math.isfinite(float(value)):
                raise RetentionPolicyError(
                    f"rule {self.name!r}: {field_name} must be finite"
                )
            if field_name != "importance_below" and float(value) < 0:
                raise RetentionPolicyError(
                    f"rule {self.name!r}: {field_name} cannot be negative"
                )
        if self.importance_below is not None and not 0.0 <= float(self.importance_below) <= 1.0:
            raise RetentionPolicyError(
                f"rule {self.name!r}: importance_below must be between 0 and 1"
            )
        for field_name in (
            "single_mention_only",
            "include_verified",
            "include_superseded",
        ):
            if not isinstance(getattr(self, field_name), bool):
                raise RetentionPolicyError(
                    f"rule {self.name!r}: {field_name} must be a boolean"
                )

    @classmethod
    def parse(cls, mapping: Mapping[str, Any]) -> RetentionRule:
        """Build a rule from decoded JSON, rejecting unknown or missing keys."""
        if not isinstance(mapping, Mapping):
            raise RetentionPolicyError("each rule must be a JSON object")
        unknown = set(mapping) - RULE_KEYS
        if unknown:
            raise RetentionPolicyError(
                "unknown rule key(s): "
                + ", ".join(sorted(str(key) for key in unknown))
                + " — allowed: "
                + ", ".join(sorted(RULE_KEYS))
            )
        if "name" not in mapping:
            raise RetentionPolicyError("each rule needs a name")
        return cls(**dict(mapping))

    def selects(
        self,
        atom: Mapping[str, Any],
        *,
        now: float,
        evidence_count: int = 1,
    ) -> bool:
        """Do this rule's *filters* describe the atom? Guards are not applied here.

        Keeping selection and refusal apart is what lets a plan say "this rule
        covers 12 atoms, and 3 of them were refused because they are verified"
        instead of silently reporting 9.
        """
        if self.category is not None and atom.get("category") != self.category:
            return False
        if self.epistemic is not None and atom.get("epistemic") != self.epistemic:
            return False
        try:
            age_days = (now - float(atom.get("ts", 0.0))) / 86400.0
        except (TypeError, ValueError):
            return False
        if self.older_than_days is not None and age_days < float(self.older_than_days):
            return False
        if self.newer_than_days is not None and age_days >= float(self.newer_than_days):
            return False
        if self.importance_below is not None:
            try:
                importance = float(atom.get("importance", 1.0))
            except (TypeError, ValueError):
                return False
            if importance >= float(self.importance_below):
                return False
        return not (self.single_mention_only and evidence_count > 1)

    def refusal(self, atom: Mapping[str, Any], *, superseded: bool = False) -> str:
        """Why a selected atom is still not purged. Empty string means "purge it".

        These are the two losses the engine will not make silently: a verified
        fact, and a superseded one that ``as_of`` recall needs. A ``keep`` rule
        is an exemption rather than a purge, so it has no guards.
        """
        if self.action != "purge":
            return ""
        if superseded and not self.include_superseded:
            return "superseded (would destroy as_of history)"
        if atom.get("epistemic") == "verified" and not self.include_verified:
            return "verified"
        return ""

    def evaluate(
        self,
        atom: Mapping[str, Any],
        *,
        now: float,
        evidence_count: int = 1,
        superseded: bool = False,
    ) -> tuple[bool, str]:
        """``(selected, reason)``, with the reason kept for a refusal."""
        if not self.selects(atom, now=now, evidence_count=evidence_count):
            return False, "filter"
        reason = self.refusal(atom, superseded=superseded)
        return (False, reason) if reason else (True, "")


def parse_rules(payload: Any) -> list[RetentionRule]:
    """Accept ``{"rules": [...]}`` or a bare list of rule objects."""
    if isinstance(payload, Mapping):
        unknown = set(payload) - {"rules"}
        if unknown:
            raise RetentionPolicyError(
                "unknown top-level key(s): " + ", ".join(sorted(str(k) for k in unknown))
            )
        if "rules" not in payload:
            raise RetentionPolicyError('a policy object needs a "rules" list')
        payload = payload["rules"]
    if isinstance(payload, (str, bytes)) or not isinstance(payload, Sequence):
        raise RetentionPolicyError('a policy must be a list of rules or {"rules": [...]}')
    rules = [
        item if isinstance(item, RetentionRule) else RetentionRule.parse(item)
        for item in payload
    ]
    if not rules:
        raise RetentionPolicyError("a policy with no rules would delete nothing")
    names = [rule.name for rule in rules]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise RetentionPolicyError("duplicate rule name(s): " + ", ".join(duplicates))
    return rules


def _digest(payload: Any) -> str:
    """SHA-256 over a canonical JSON encoding, so two processes agree byte for byte."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def rule_payload(rule: RetentionRule) -> dict[str, Any]:
    return {
        "name": rule.name,
        "action": rule.action,
        "category": rule.category,
        "epistemic": rule.epistemic,
        "older_than_days": rule.older_than_days,
        "newer_than_days": rule.newer_than_days,
        "importance_below": rule.importance_below,
        "single_mention_only": rule.single_mention_only,
        "include_verified": rule.include_verified,
        "include_superseded": rule.include_superseded,
    }


def policy_digest(rules: Sequence[RetentionRule]) -> str:
    """A stable identity for a policy: same rules, same digest, whatever the JSON layout."""
    return _digest({"version": 1, "rules": [rule_payload(rule) for rule in rules]})


def plan_digest(
    rules: Sequence[RetentionRule],
    user_id: str | None,
    selections: Sequence[tuple[str, str]],
) -> str:
    """The identity of one *decision*: these rules, this scope, these atoms.

    Deliberately independent of the wall clock, so the hash a human approves in
    a dry run is the hash an apply can be held to. If a single atom different
    was selected, or a rule changed, or the scope moved, the hash changes and
    an approved plan cannot be executed by accident.
    """
    return _digest(
        {
            "version": 1,
            "user_id": user_id,
            "policy": policy_digest(rules),
            "selections": sorted([rule, atom_id] for rule, atom_id in selections),
        }
    )


def chain_hash(previous: str, payload: dict[str, Any]) -> str:
    """One link: this entry's body, chained to the previous entry's hash."""
    return _digest({"prev": previous, "entry": payload})


__all__ = [
    "ACTIONS",
    "RULE_KEYS",
    "RetentionPolicyError",
    "RetentionRule",
    "chain_hash",
    "parse_rules",
    "plan_digest",
    "policy_digest",
    "rule_payload",
]
