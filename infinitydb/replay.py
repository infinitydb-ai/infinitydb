#!/usr/bin/env python3
"""`python -m infinitydb.replay` — watch memory change, then prove it.

One command, no database file, no configuration, no model call, no network.
It writes a short conversation in two sessions, asks what the agent knows now,
asks what it knew before the change, lists the contradictions that were
detected, replays the stored history in event-time order, and verifies the
provenance of the answer it returns.

    python -m infinitydb.replay
    python -m infinitydb.replay --json
    python -m infinitydb.replay --out replay-report.json

The run is deterministic: fixed event times, fixed text. `state_digest` is a
SHA-256 over the stored facts and the answers, so two people running this on
different machines can compare one string. Exit code 0 means every check held
(both answers, both contradictions, every proof verified).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone

from infinitydb import InfinityDB

USER = "demo"
NOW = 1711929600.0  # 2024-04-01
OLD_QUERY_TIME = 1706745600.0  # 2024-02-01, between the two sessions

# Fixed event times so the output is identical on every machine.
SESSIONS = [
    (
        "s1",
        1705276800.0,  # 2024-01-15
        [
            "I live in Berlin and I work at Acme.",
            "My budget for the new cluster is forty thousand euros.",
            "I prefer morning calls and short answers.",
        ],
    ),
    (
        "s2",
        1709251200.0,  # 2024-03-01
        [
            "I live in Lisbon and I work at a ceramics studio.",
            "I prefer written updates and short answers.",
        ],
    ),
]

QUESTIONS = [
    ("where does the user live", "Lisbon", "Berlin"),
    ("where does the user work", "ceramics studio", "Acme"),
]

EXPECTED_CHANGES = [
    ("I live in Berlin", "I live in Lisbon"),
    ("I work at Acme", "I work at a ceramics studio"),
]


def _date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _short(text: str, limit: int = 72) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _proof_summary(proof: dict | None) -> dict:
    if not proof:
        return {"present": False, "verified": False}
    return {
        "present": True,
        "verified": bool(proof.get("verified")),
        "source_sentence": proof.get("raw_snippet", ""),
        "fact_hash": proof.get("hash", ""),
        "source_log_id": proof.get("source_log_id", ""),
    }


def run() -> dict:
    """Execute the replay and return a JSON-serialisable report."""
    db = InfinityDB(":memory:")
    try:
        timeline: list[dict] = []
        for session_id, ts, turns in SESSIONS:
            for turn in turns:
                db.add(turn, user_id=USER, session_id=session_id, ts=ts)
                timeline.append(
                    {"ts": ts, "date": _date(ts), "session": session_id, "turn": turn}
                )

        answers: list[dict] = []
        checks: dict[str, bool] = {}

        for index, (query, now_token, past_token) in enumerate(QUESTIONS):
            now_hits = db.recall(query, n=3, user_id=USER, now=NOW).get("results", [])
            past_hits = db.recall(
                query, n=3, user_id=USER, as_of=OLD_QUERY_TIME, now=NOW
            ).get("results", [])

            top_now = now_hits[0] if now_hits else None
            now_facts = [h["fact"] for h in now_hits]
            past_facts = [h["fact"] for h in past_hits]
            proof = db.get_proof(top_now["id"]) if top_now else None

            now_ok = bool(now_facts) and now_token.lower() in now_facts[0].lower()
            past_ok = bool(past_facts) and past_token.lower() in past_facts[0].lower()
            proof_ok = bool(proof and proof.get("verified"))

            checks[f"q{index + 1}_current_answer"] = now_ok
            checks[f"q{index + 1}_past_answer"] = past_ok
            checks[f"q{index + 1}_proof_verified"] = proof_ok

            answers.append(
                {
                    "query": query,
                    "now": {
                        "as_of": _date(NOW),
                        "facts": now_facts,
                        "top_fact": top_now["fact"] if top_now else None,
                        "top_score": round(float(top_now["score"]), 4) if top_now else None,
                        "proof": _proof_summary(proof),
                    },
                    "past": {
                        "as_of": _date(OLD_QUERY_TIME),
                        "facts": past_facts,
                    },
                }
            )

        # What changed: superseded pairs, ordered by the event time of the new fact.
        atom_ts = {
            row["id"]: row["ts"]
            for row in db.conn.execute(
                "SELECT id, ts FROM l1_atoms WHERE user_id = ?", (USER,)
            ).fetchall()
        }
        changes = [
            {
                "old_fact": row["old_fact"],
                "new_fact": row["new_fact"],
                "category": row["category"],
                "old_from": _date(atom_ts.get(row["old_atom_id"], 0.0)),
                "new_from": _date(atom_ts.get(row["new_atom_id"], 0.0)),
            }
            for row in db.contradictions(USER)
        ]
        changes.sort(key=lambda c: (c["new_from"], c["old_fact"], c["new_fact"]))

        found_pairs = [(c["old_fact"], c["new_fact"]) for c in changes]
        for old, new in EXPECTED_CHANGES:
            hit = any(old in o and new in n for o, n in found_pairs)
            checks[f"change:{old} -> {new}"] = hit

        # Replay history from the stored rows in event-time order.
        rows = db.conn.execute(
            """SELECT l.session_id AS session_id, a.ts AS ts, a.fact AS fact,
                      a.category AS category
               FROM l1_atoms a LEFT JOIN l0_logs l ON a.source_id = l.id
               WHERE a.user_id = ?
               ORDER BY a.ts ASC, a.fact ASC""",
            (USER,),
        ).fetchall()
        history = [
            {
                "date": _date(row["ts"]),
                "ts": row["ts"],
                "session": row["session_id"],
                "fact": row["fact"],
                "category": row["category"],
            }
            for row in rows
        ]

        digest_input = {
            "history": [(h["ts"], h["fact"], h["category"]) for h in history],
            "answers": [
                (a["query"], a["now"]["top_fact"], a["past"]["facts"]) for a in answers
            ],
            "changes": [(c["old_fact"], c["new_fact"]) for c in changes],
        }
        state_digest = hashlib.sha256(
            json.dumps(digest_input, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        return {
            "command": "infinitydb replay",
            "ok": all(checks.values()),
            "checks": checks,
            "sessions": [
                {"session": sid, "date": _date(ts), "turns": len(turns)}
                for sid, ts, turns in SESSIONS
            ],
            "timeline": timeline,
            "answers": answers,
            "changes": changes,
            "history": history,
            "state_digest": state_digest,
            "stats": {
                k: v
                for k, v in db.stats().items()
                if k.startswith(("l1_atom", "l6_"))
            },
        }
    finally:
        db.close()


def render(report: dict) -> str:
    out: list[str] = []
    out.append("InfinityDB Memory Replay — no model calls, no network")
    out.append("")
    out.append(f"Step 1 — Remember ({len(report['sessions'])} sessions, "
               f"{len(report['timeline'])} turns)")
    for event in report["timeline"]:
        out.append(f"  {event['date']}  [{event['session']}]  {_short(event['turn'])}")
    out.append("")

    out.append("Step 2 — Ask now and ask about the past")
    for answer in report["answers"]:
        out.append(f"  Q: {answer['query']}")
        now = answer["now"]
        out.append(f"    now ({now['as_of']}): {now['top_fact']!r}")
        proof = now["proof"]
        if proof["present"]:
            out.append(
                f"      proof verified: {str(proof['verified']).lower()}   "
                f"source: {_short(proof['source_sentence'])!r}"
            )
            out.append(f"      fact hash: {proof['fact_hash'][:16]}…")
        else:
            out.append("      proof: none")
        past = answer["past"]
        out.append(f"    then ({past['as_of']}): {past['facts'][0] if past['facts'] else '(none)'!r}")
        out.append("")

    out.append("Step 3 — What changed (contradictions detected, nothing deleted)")
    for change in report["changes"]:
        out.append(
            f"  {change['new_from']}: {change['old_fact']!r} -> {change['new_fact']!r}"
        )
    if not report["changes"]:
        out.append("  (no contradictions detected)")
    out.append("")

    out.append(f"Step 4 — Replay stored history ({len(report['history'])} facts, event-time order)")
    for item in report["history"]:
        out.append(f"  {item['date']}  [{item['session']}]  {_short(item['fact'])}")
    out.append("")
    out.append(f"  state digest: sha256:{report['state_digest']}")
    out.append("")

    failed = [name for name, ok in report["checks"].items() if not ok]
    if failed:
        out.append(f"RESULT: FAIL ({len(failed)} checks failed: {', '.join(failed)})")
    else:
        out.append(f"RESULT: PASS ({len(report['checks'])} checks: answers, past state, "
                   "changes, proofs)")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Watch an agent remember, change, resolve a conflict and replay its history."
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--out", default=None, help="write the report JSON to this path")
    args = parser.parse_args(argv)

    report = run()
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, sort_keys=True)
            handle.write("\n")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
