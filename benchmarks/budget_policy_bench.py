#!/usr/bin/env python3
"""Budget-policy benchmark: does a per-question envelope beat a constant 600?

Every arm is measured on the *same* ingested store for every question, so the
comparison is paired and no arm gets an easier corpus. The arms are:

    fixed_600   the current default used by every published LongMemEval artifact
    policy      ``recall(budget_policy=True)``: factual 250 / preference 400 /
                temporal 500 / multi_session 800 / procedural 800
    fixed_250, fixed_400, fixed_800   the policy's envelopes as constants, so a
                policy result can be attributed to classification rather than to
                one lucky budget

Retrieval only: no reader, no judge. Tokens are tiktoken ``cl100k_base`` counts
of the memories actually returned.

Usage::

    python benchmarks/budget_policy_bench.py --sample 3     # smoke
    python benchmarks/budget_policy_bench.py                 # all 470 questions
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import statistics
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
for _path in (str(REPO_ROOT), str(HERE / "arena"), str(HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import consolidation_curve as cc  # noqa: E402  (entry cache, ordering, scoring)

from longmemeval_bench import (  # noqa: E402
    build_token_counter,
    classify_ability,
    get_git_commit,
    percentile,
    scored_items,
    turn_text,
)
from infinitydb.core.engine import InfinityDB  # noqa: E402

DEFAULT_DATA_PATH = HERE / "data" / "longmemeval_s_cleaned.json"
DEFAULT_OUTPUT_PATH = HERE / "longmemeval-s-budget-policy.json"
USER = "lme"
ARMS: tuple[tuple[str, int | None, bool], ...] = (
    ("fixed_600", 600, False),
    ("policy", None, True),
    ("fixed_250", 250, False),
    ("fixed_400", 400, False),
    ("fixed_800", 800, False),
)


def run_question(
    entry: Any,
    *,
    top_k: int,
    token_counter: Any,
) -> dict[str, Any]:
    db = InfinityDB()
    try:
        started = time.perf_counter()
        for session_id, ts, role, content in entry.turns():
            db.add(
                turn_text(role, content),
                user_id=USER,
                session_id=session_id,
                ts=ts or None,
                auto_supersede=False,
            )
        ingest_seconds = time.perf_counter() - started

        arms: dict[str, Any] = {}
        for name, budget, policy in ARMS:
            kwargs: dict[str, Any] = {
                "n": top_k,
                "user_id": USER,
                "now": entry.question_ts or None,
                "reinforce": False,
                "include_policies": False,
                "token_counter": token_counter,
            }
            if policy:
                kwargs["budget_policy"] = True
            else:
                kwargs["budget_tokens"] = budget
            started = time.perf_counter()
            result = db.recall(entry.question, **kwargs)
            search_ms = (time.perf_counter() - started) * 1000.0
            items = list(result.get("results", []))
            resolved = scored_items(db, items)
            scores = cc.score_resolved(entry, resolved)
            arms[name] = {
                "tokens": sum(token_counter(text) for _sid, _raw, text in resolved),
                "search_ms": round(search_ms, 2),
                "returned_items": len(items),
                "query_class": (result.get("budget") or {}).get("query_class"),
                **scores,
            }
    finally:
        db.close()

    return {
        "question_id": entry.question_id,
        "ability": classify_ability(entry),
        "turns": sum(len(session) for session in entry.sessions),
        "ingest_seconds": round(ingest_seconds, 3),
        "arms": arms,
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    baseline = "fixed_600"
    summary: dict[str, Any] = {}
    for name, _budget, _policy in ARMS:
        cells = [row["arms"][name] for row in rows if name in row["arms"]]
        if not cells:
            continue
        ku = [cell["ku"] for cell in cells if cell["ku"] is not None]
        mean_tokens = statistics.fmean(cell["tokens"] for cell in cells)
        entry: dict[str, Any] = {
            "questions": len(cells),
            "mean_tokens": round(mean_tokens, 1),
            "p50_ms": percentile([cell["search_ms"] for cell in cells], 0.50),
            "p95_ms": percentile([cell["search_ms"] for cell in cells], 0.95),
            "session_any_at_k_pct": round(
                100.0 * sum(bool(c["session_any"]) for c in cells) / len(cells), 2
            ),
            "session_all_at_k_pct": round(
                100.0 * sum(bool(c["session_all"]) for c in cells) / len(cells), 2
            ),
            "turn_any_at_k_pct": round(
                100.0 * sum(bool(c["turn_any"]) for c in cells) / len(cells), 2
            ),
            "ku_ordering_pct": (
                round(100.0 * sum(bool(v) for v in ku) / len(ku), 2) if ku else None
            ),
            "empty_result_rate_pct": round(
                100.0 * sum(1 for c in cells if c["returned_items"] == 0) / len(cells), 2
            ),
        }
        if name != baseline and baseline in summary:
            base = summary[baseline]
            entry["vs_baseline"] = {
                "token_change_pct": round(
                    100.0 * (mean_tokens - base["mean_tokens"]) / base["mean_tokens"], 2
                )
                if base["mean_tokens"]
                else 0.0,
                "session_any_delta_pp": round(
                    entry["session_any_at_k_pct"] - base["session_any_at_k_pct"], 2
                ),
                "session_all_delta_pp": round(
                    entry["session_all_at_k_pct"] - base["session_all_at_k_pct"], 2
                ),
                "turn_any_delta_pp": round(
                    entry["turn_any_at_k_pct"] - base["turn_any_at_k_pct"], 2
                ),
                "ku_delta_pp": (
                    None
                    if entry["ku_ordering_pct"] is None or base["ku_ordering_pct"] is None
                    else round(entry["ku_ordering_pct"] - base["ku_ordering_pct"], 2)
                ),
                "paired": (
                    "same stores; every arm answers the same question on the same ingest"
                ),
            }
        summary[name] = entry
    if "policy" in summary:
        classes: dict[str, int] = {}
        for row in rows:
            cls = row["arms"]["policy"].get("query_class")
            if cls:
                classes[cls] = classes.get(cls, 0) + 1
        summary["policy"]["query_classes"] = dict(sorted(classes.items()))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Paired budget-policy benchmark for InfinityDB.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--data-path", type=Path, default=DEFAULT_DATA_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH)
    parser.add_argument("--entries-cache", type=Path,
                        default=HERE / ".cache" / "lme_entries.pkl.gz")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--sample", type=int, default=None)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--max-questions", type=int, default=None)
    parser.add_argument("--no-resume", action="store_true")
    args = parser.parse_args()

    if not args.data_path.exists():
        raise SystemExit(f"LongMemEval data not found at {args.data_path}")

    with args.data_path.open("rb") as handle:
        dataset_sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
    all_entries = cc.load_entries(args.data_path, args.entries_cache)
    entries = [e for e in all_entries if not e.question_id.endswith("_abs")]
    if args.sample:
        from collections import defaultdict

        by_ability: dict[str, list[Any]] = defaultdict(list)
        for entry in entries:
            by_ability[classify_ability(entry)].append(entry)
        picked: list[Any] = []
        for ability in sorted(by_ability):
            group = by_ability[ability]
            step = max(1, len(group) // args.sample)
            picked.extend(group[::step][: args.sample])
        entries = picked
    if args.max_questions is not None:
        entries = entries[: args.max_questions]
    entries = cc.interleave(entries)
    if args.count is not None:
        entries = entries[args.start : args.start + max(0, args.count)]
    elif args.start:
        entries = entries[args.start :]

    token_counter, tokenizer_name = build_token_counter("cl100k_base")
    fingerprint = hashlib.sha256(
        json.dumps({"dataset": dataset_sha256, "k": args.k, "arms": [a[0] for a in ARMS]},
                   sort_keys=True).encode()
    ).hexdigest()[:16]

    checkpoint = args.output.with_suffix(".jsonl")
    if args.no_resume and checkpoint.exists():
        checkpoint.unlink()
    done: set[str] = set()
    if checkpoint.exists():
        for line in checkpoint.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("fingerprint") == fingerprint:
                done.add(row["question_id"])

    pending = [entry for entry in entries if entry.question_id not in done]
    print(
        f"budget policy: {len(entries)} selected, {len(done)} done, {len(pending)} to run, "
        f"arms={[a[0] for a in ARMS]}"
    )
    started = time.time()
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint.open("a", encoding="utf-8") as handle:
        for index, entry in enumerate(pending, start=1):
            row = run_question(entry, top_k=args.k, token_counter=token_counter)
            row["fingerprint"] = fingerprint
            handle.write(json.dumps(row) + "\n")
            handle.flush()
            if index % 10 == 0 or index == len(pending):
                print(f"  {index}/{len(pending)} ({entry.question_id})")

    rows_by_id: dict[str, dict[str, Any]] = {}
    for line in checkpoint.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("fingerprint") == fingerprint:
            rows_by_id[row["question_id"]] = row
    rows = list(rows_by_id.values())

    summary = summarize(rows)
    report = {
        "benchmark": "longmemeval-s-budget-policy",
        "schema_version": "1.0",
        "git_commit": get_git_commit(),
        "run_fingerprint": fingerprint,
        "note": (
            "All arms answer the same question on the same ingested store. "
            "Retrieval only, no reader or judge. Abstention questions excluded."
        ),
        "dataset": {
            "path": str(args.data_path),
            "sha256": dataset_sha256,
            "questions_scored": len(rows),
            "slice": {"start": args.start, "count": args.count, "sample": args.sample},
        },
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "tokenizer": tokenizer_name,
            "top_k": args.k,
            "elapsed_seconds": round(time.time() - started, 1),
        },
        "arms": summary,
        "per_question": rows,
    }

    print()
    header = (
        f"{'arm':>10} {'tokens':>7} {'p50':>7} {'sess_any':>9} {'sess_all':>9} "
        f"{'turn_any':>9} {'ku':>7} {'d_tok%':>7} {'d_any':>7}"
    )
    print(header)
    print("-" * len(header))
    for name, _budget, _policy in ARMS:
        cell = summary.get(name)
        if not cell:
            continue
        ku = "-" if cell["ku_ordering_pct"] is None else f"{cell['ku_ordering_pct']:.1f}"
        delta = cell.get("vs_baseline", {})
        print(
            f"{name:>10} {cell['mean_tokens']:>7.1f} {cell['p50_ms']:>7.1f} "
            f"{cell['session_any_at_k_pct']:>9.2f} {cell['session_all_at_k_pct']:>9.2f} "
            f"{cell['turn_any_at_k_pct']:>9.2f} {ku:>7} "
            f"{delta.get('token_change_pct', 0.0):>7.2f} "
            f"{delta.get('session_any_delta_pp', 0.0):>7.2f}"
        )
    if "policy" in summary:
        print(f"\npolicy classes: {summary['policy']['query_classes']}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nwrote {args.output} ({len(rows)} questions) and {checkpoint}")


if __name__ == "__main__":
    main()
