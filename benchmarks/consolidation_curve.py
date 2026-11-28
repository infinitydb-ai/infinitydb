#!/usr/bin/env python3
"""LongMemEval-S consolidation curve for InfinityDB (Tier 3).

Answers one question with a measurement rather than a claim: **what does
deterministic consolidation cost, and where does it start to hurt retrieval?**

Each question's haystack is ingested once into a fresh database, then the same
store is queried at cycle 0 (no consolidation) and after each requested number
of consolidation cycles. A cycle is one `InfinityDB.consolidate()` pass with a
successively higher retention floor, so later cycles archive more cold
single-mention atoms than earlier ones:

    cycle 1  tau = 0.02
    cycle 2  tau = 0.05
    cycle 3  tau = 0.10
    cycle 5  tau = 0.25

Dedupe and promotion reach their fixpoint on the first pass (a pass is a pure
function of the atoms, so it is idempotent); the retention floor is the only
knob a later cycle can still turn. That is stated here because it is the
honest reading of the curve: any change between cycles 2, 3 and 5 is archival,
not merging.

A raw-context arm is computed for every question: the BPE cost of the entire
haystack, which is what "stuff the window" would cost. It is not a retrieval
arm — it has no ranker and no recall — so it contributes tokens and assembly
time only. Comparing its tokens to a retrieval arm's tokens is the
token-reduction number in the report.

Usage::

    python benchmarks/consolidation_curve.py --sample 10     # smoke (~1 min)
    python benchmarks/consolidation_curve.py                  # full 500 questions
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import pickle
import platform
import statistics
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
for _path in (str(REPO_ROOT), str(HERE / "arena")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import longmemeval  # noqa: E402  (the arena loader: one schema authority)

from longmemeval_bench import (  # noqa: E402
    build_token_counter,
    classify_ability,
    evidence_of,
    get_git_commit,
    percentile,
    scored_items,
    turn_text,
)
from infinitydb.core.engine import InfinityDB  # noqa: E402

DEFAULT_DATA_PATH = HERE / "data" / "longmemeval_s_cleaned.json"
DEFAULT_OUTPUT_PATH = HERE / "longmemeval-s-consolidation.json"
USER = "lme"
TAU_BY_CYCLE = {1: 0.02, 2: 0.05, 3: 0.10, 5: 0.25}


def interleave(entries: list[Any]) -> list[Any]:
    """Round-robin the abilities so any slice is a mix, not one block.

    The dataset file is grouped by question id, so taking the first N rows
    samples one ability. Every slice of this ordering covers all of them.
    """
    from collections import defaultdict

    buckets: dict[str, list[Any]] = defaultdict(list)
    for entry in entries:
        buckets[classify_ability(entry)].append(entry)
    ordered: list[Any] = []
    for name in sorted(buckets):
        ordered.extend(buckets[name])
    mixed: list[Any] = []
    position = 0
    while any(position < len(bucket) for bucket in buckets.values()):
        for name in sorted(buckets):
            bucket = buckets[name]
            if position < len(bucket):
                mixed.append(bucket[position])
        position += 1
    return mixed


def load_entries(path: Path, cache: Path | None) -> list[Any]:
    """Load entries from a pickle cache when available, else from the JSON.

    Parsing the 265 MB JSON takes minutes on a slow disk and about two seconds
    from the cache, which is the difference between a five-minute chunk and a
    run that cannot finish inside a shell timeout.
    """
    if cache is not None and cache.exists():
        with gzip.open(cache, "rb") as handle:
            return pickle.load(handle)
    entries = longmemeval.load(path)
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(cache, "wb", compresslevel=1) as handle:
            pickle.dump(entries, handle, protocol=5)
    return entries


def tau_for_cycle(cycle: int) -> float:
    if cycle in TAU_BY_CYCLE:
        return TAU_BY_CYCLE[cycle]
    return min(0.9, 0.02 * (2 ** (cycle - 1)))


def score_resolved(entry: Any, resolved: list[tuple[str, str, str]]) -> dict[str, Any]:
    """Session/turn/ordering scores for one returned set (same rules as the bench)."""
    evidence_turns, answer_sessions = evidence_of(entry)
    present = {str(session_id) for session_id in entry.session_ids}
    usable = answer_sessions & present
    returned_sessions = [session_id for session_id, _raw, _text in resolved]
    returned_turns = {(session_id, raw) for session_id, raw, _text in resolved}

    row = {
        "session_any": bool(set(returned_sessions) & usable),
        "session_all": bool(usable) and usable <= set(returned_sessions),
        "turn_any": bool(evidence_turns & returned_turns),
        "ku": None,
    }
    if classify_ability(entry) == "knowledge-update" and len(usable) >= 2:
        session_ts = {
            str(session_id): ts
            for session_id, ts in zip(entry.session_ids, entry.session_ts)
        }
        ordered = sorted(usable, key=lambda sid: session_ts.get(sid, 0.0))
        oldest, newest = ordered[0], ordered[-1]

        def rank_of(target: str) -> int | None:
            for rank, session_id in enumerate(returned_sessions, start=1):
                if session_id == target:
                    return rank
            return None

        oldest_rank, newest_rank = rank_of(oldest), rank_of(newest)
        if newest_rank is not None and oldest_rank is not None:
            row["ku"] = newest_rank < oldest_rank
        elif newest_rank is not None:
            row["ku"] = True
        elif oldest_rank is not None:
            row["ku"] = False
    return row


def run_question(
    entry: Any,
    *,
    cycles: list[int],
    top_k: int,
    budget_tokens: int | None,
    token_counter: Any,
) -> dict[str, Any]:
    db = InfinityDB()
    try:
        started = time.perf_counter()
        texts: list[str] = []
        turns = 0
        for session_id, ts, role, content in entry.turns():
            text = turn_text(role, content)
            texts.append(text)
            db.add(
                text,
                user_id=USER,
                session_id=session_id,
                ts=ts or None,
                auto_supersede=False,
            )
            turns += 1
        ingest_seconds = time.perf_counter() - started

        raw_tokens = sum(token_counter(text) for text in texts)
        started = time.perf_counter()
        raw_context = "\n".join(texts)  # noqa: F841 - assembling is what is timed
        raw_assembly_ms = (time.perf_counter() - started) * 1000.0

        recall_kwargs: dict[str, Any] = {
            "n": top_k,
            "user_id": USER,
            "now": entry.question_ts or None,
            "reinforce": False,
            "include_policies": False,
        }
        if budget_tokens is not None:
            recall_kwargs["budget_tokens"] = budget_tokens
            recall_kwargs["token_counter"] = token_counter

        per_cycle: dict[str, Any] = {}
        for cycle in cycles:
            consolidation = None
            if cycle > 0:
                tau = tau_for_cycle(cycle)
                started = time.perf_counter()
                report = db.consolidate(
                    USER, tau=tau, now=entry.question_ts or None
                )
                consolidation_ms = (time.perf_counter() - started) * 1000.0
                consolidation = {
                    "tau": tau,
                    "atoms_merged": report["atoms_merged"],
                    "promoted": report["promoted"],
                    "archived": report["archived"],
                    "elapsed_ms": round(consolidation_ms, 2),
                }

            started = time.perf_counter()
            result = db.recall(entry.question, **recall_kwargs)
            search_ms = (time.perf_counter() - started) * 1000.0
            items = list(result.get("results", []))
            resolved = scored_items(db, items)
            scores = score_resolved(entry, resolved)
            per_cycle[str(cycle)] = {
                "tokens": sum(token_counter(text) for _sid, _raw, text in resolved),
                "returned_items": len(items),
                "search_ms": round(search_ms, 2),
                "consolidation": consolidation,
                **scores,
            }
    finally:
        db.close()

    return {
        "question_id": entry.question_id,
        "ability": classify_ability(entry),
        "sessions": len(entry.session_ids),
        "turns": turns,
        "raw_tokens": raw_tokens,
        "raw_assembly_ms": round(raw_assembly_ms, 3),
        "ingest_seconds": round(ingest_seconds, 3),
        "cycles": per_cycle,
    }


def summarize(rows: list[dict[str, Any]], cycles: list[int]) -> dict[str, Any]:
    mean_raw = statistics.fmean(row["raw_tokens"] for row in rows) if rows else 0.0
    summary: dict[str, Any] = {}
    for cycle in cycles:
        cells = [
            row["cycles"][str(cycle)]
            for row in rows
            if str(cycle) in row["cycles"]
        ]
        if not cells:
            continue
        mean_tokens = statistics.fmean(cell["tokens"] for cell in cells)
        ku = [cell["ku"] for cell in cells if cell["ku"] is not None]
        consolidations = [
            cell["consolidation"] for cell in cells if cell["consolidation"]
        ]
        entry = {
            "questions": len(cells),
            "mean_tokens": round(mean_tokens, 1),
            "token_reduction_vs_raw_pct": (
                round(100.0 * (1.0 - mean_tokens / mean_raw), 2) if mean_raw else 0.0
            ),
            "p50_ms": percentile([cell["search_ms"] for cell in cells], 0.50),
            "p95_ms": percentile([cell["search_ms"] for cell in cells], 0.95),
            "session_any_at_k_pct": round(
                100.0 * sum(bool(cell["session_any"]) for cell in cells) / len(cells), 2
            ),
            "session_all_at_k_pct": round(
                100.0 * sum(bool(cell["session_all"]) for cell in cells) / len(cells), 2
            ),
            "turn_any_at_k_pct": round(
                100.0 * sum(bool(cell["turn_any"]) for cell in cells) / len(cells), 2
            ),
            "ku_ordering_pct": (
                round(100.0 * sum(bool(value) for value in ku) / len(ku), 2) if ku else None
            ),
            "ku_questions": len(ku),
            "empty_result_rate_pct": round(
                100.0 * sum(1 for cell in cells if cell["returned_items"] == 0) / len(cells), 2
            ),
            "mean_atoms_merged": (
                round(statistics.fmean(item["atoms_merged"] for item in consolidations), 2)
                if consolidations
                else 0.0
            ),
            "mean_promoted": (
                round(statistics.fmean(item["promoted"] for item in consolidations), 2)
                if consolidations
                else 0.0
            ),
            "mean_archived": (
                round(statistics.fmean(item["archived"] for item in consolidations), 2)
                if consolidations
                else 0.0
            ),
            "consolidation_ms_p50": (
                percentile([item["elapsed_ms"] for item in consolidations], 0.50)
                if consolidations
                else None
            ),
        }
        summary[str(cycle)] = entry
    return summary


def find_degradation(summary: dict[str, Any], cycles: list[int]) -> dict[str, Any]:
    """First cycle whose session-any falls below the no-consolidation baseline."""
    baseline = summary.get("0", {}).get("session_any_at_k_pct")
    if baseline is None:
        return {"first_degrading_cycle": None, "reason": "no baseline cycle"}
    ordered = [cycle for cycle in sorted(cycles) if cycle > 0 and str(cycle) in summary]
    for cycle in ordered:
        value = summary[str(cycle)]["session_any_at_k_pct"]
        if value < baseline:
            return {
                "first_degrading_cycle": cycle,
                "session_any_drop_pp": round(baseline - value, 2),
                "baseline_pct": baseline,
                "value_at_cycle_pct": value,
                "tau": tau_for_cycle(cycle),
            }
    return {
        "first_degrading_cycle": None,
        "baseline_pct": baseline,
        "reason": "no cycle measured below the no-consolidation baseline",
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="LongMemEval-S consolidation curve for InfinityDB.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--data-path", type=Path, default=DEFAULT_DATA_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH)
    parser.add_argument("--cycles", nargs="*", type=int, default=[0, 1, 2, 3, 5])
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--budget-tokens", type=int, default=600)
    parser.add_argument("--sample", type=int, default=None, help="Evenly spaced N questions per ability.")
    parser.add_argument("--max-questions", type=int, default=None)
    parser.add_argument(
        "--entries-cache",
        type=Path,
        default=HERE / ".cache" / "lme_entries.pkl.gz",
        help="Pickle cache of the parsed dataset (built on first run, ~1.4 s to reload).",
    )
    parser.add_argument("--start", type=int, default=0, help="Offset into the ordered question list.")
    parser.add_argument("--count", type=int, default=None, help="How many questions to run (0 = aggregate only).")
    parser.add_argument("--no-resume", action="store_true")
    args = parser.parse_args()

    if not args.data_path.exists():
        raise SystemExit(
            f"LongMemEval data not found at {args.data_path}.\n"
            "Download it with:\n"
            "  curl -L -o benchmarks/data/longmemeval_s_cleaned.json \\\n"
            "    https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json"
        )
    cycles = sorted({cycle for cycle in args.cycles if cycle >= 0})
    if 0 not in cycles:
        raise SystemExit("cycle 0 (no consolidation) is required as the baseline")

    # Streamed, because ``read_bytes`` on a 265 MB file through many small reads
    # is the single slowest thing in this script on a network-mounted disk.
    with args.data_path.open("rb") as handle:
        dataset_sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
    all_entries = [
        entry
        for entry in load_entries(args.data_path, args.entries_cache)
        # Abstention questions have no answerable evidence, so a retrieval curve
        # cannot score them; they belong to the abstention harness instead.
        if not entry.question_id.endswith("_abs")
    ]
    entries = all_entries
    if args.sample:
        from collections import defaultdict

        by_ability: dict[str, list[Any]] = defaultdict(list)
        for entry in entries:
            by_ability[classify_ability(entry)].append(entry)
        picked = []
        for ability in sorted(by_ability):
            group = by_ability[ability]
            step = max(1, len(group) // args.sample)
            picked.extend(group[::step][: args.sample])
        entries = picked
    if args.max_questions is not None:
        entries = entries[: args.max_questions]
    # Stable, mixed ordering first, then the slice: a chunk is a sample of every
    # ability rather than one contiguous block of the file.
    entries = interleave(entries)
    if args.count is not None:
        entries = entries[args.start : args.start + max(0, args.count)]
    elif args.start:
        entries = entries[args.start :]

    token_counter, tokenizer_name = build_token_counter("cl100k_base")
    budget_tokens = None if args.budget_tokens <= 0 else args.budget_tokens
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "dataset": dataset_sha256,
                "cycles": cycles,
                "k": args.k,
                "budget_tokens": budget_tokens,
            },
            sort_keys=True,
        ).encode()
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
        f"consolidation curve: {len(entries)} questions, {len(done)} already done, "
        f"{len(pending)} to run, cycles={cycles}, k={args.k}, "
        f"budget={budget_tokens or 'unbudgeted'}"
    )
    started = time.time()
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint.open("a", encoding="utf-8") as handle:
        for index, entry in enumerate(pending, start=1):
            row = run_question(
                entry,
                cycles=cycles,
                top_k=args.k,
                budget_tokens=budget_tokens,
                token_counter=token_counter,
            )
            row["fingerprint"] = fingerprint
            handle.write(json.dumps(row) + "\n")
            handle.flush()
            if index % 10 == 0 or index == len(pending):
                print(f"  {index}/{len(pending)} ({entry.question_id})")

    # Aggregate every completed question for this fingerprint, not just the
    # slice this invocation ran: chunked runs share one checkpoint and one report.
    rows_by_id: dict[str, dict[str, Any]] = {}
    for line in checkpoint.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue  # a run killed mid-write can leave a partial line
        if row.get("fingerprint") == fingerprint:
            rows_by_id[row["question_id"]] = row
    rows = list(rows_by_id.values())

    summary = summarize(rows, cycles)
    report: dict[str, Any] = {
        "benchmark": "longmemeval-s-consolidation-curve",
        "schema_version": "1.0",
        "git_commit": get_git_commit(),
        "run_fingerprint": fingerprint,
        "note": (
            "Dedupe and promotion reach their fixpoint on cycle 1 (the pass is "
            "idempotent); later cycles raise the retention floor, so everything "
            "after cycle 1 is archival. Abstention questions are excluded."
        ),
        "tau_schedule": {str(cycle): tau_for_cycle(cycle) for cycle in cycles if cycle > 0},
        "dataset": {
            "path": str(args.data_path),
            "sha256": dataset_sha256,
            "questions_in_dataset": len(all_entries),
            "questions_selected": len(entries),
            "questions_scored": len(rows),
            "slice": {"start": args.start, "count": args.count, "sample": args.sample},
        },
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "tokenizer": tokenizer_name,
            "backend": "sqlite",
            "top_k": args.k,
            "budget_tokens": budget_tokens,
            "elapsed_seconds": round(time.time() - started, 1),
        },
        "raw_context_baseline": {
            "mean_tokens": round(statistics.fmean(row["raw_tokens"] for row in rows), 1)
            if rows
            else 0.0,
            "p50_assembly_ms": percentile([row["raw_assembly_ms"] for row in rows], 0.50),
            "note": (
                "Cost of concatenating the whole haystack per question. No ranker, "
                "no recall: tokens and assembly time only, and not a model prefill."
            ),
        },
        "cycles": summary,
        "degradation": find_degradation(summary, cycles),
        "per_question": rows,
    }

    print()
    header = (
        f"{'cycle':>5} {'mean_tok':>9} {'vs_raw%':>8} {'p50_ms':>8} "
        f"{'sess_any':>9} {'sess_all':>9} {'ku_ord':>7} {'arch/q':>7} {'prom/q':>7}"
    )
    print(header)
    print("-" * len(header))
    for cycle in cycles:
        cell = summary.get(str(cycle))
        if not cell:
            continue
        ku = "-" if cell["ku_ordering_pct"] is None else f"{cell['ku_ordering_pct']:.1f}"
        print(
            f"{cycle:>5} {cell['mean_tokens']:>9.1f} "
            f"{cell['token_reduction_vs_raw_pct']:>8.2f} "
            f"{cell['p50_ms']:>8.1f} {cell['session_any_at_k_pct']:>9.2f} "
            f"{cell['session_all_at_k_pct']:>9.2f} {ku:>7} "
            f"{cell['mean_archived']:>7.2f} {cell['mean_promoted']:>7.2f}"
        )
    print(f"\nraw-context arm: {report['raw_context_baseline']['mean_tokens']:.0f} tokens/question")
    degradation = report["degradation"]
    if degradation.get("first_degrading_cycle") is None:
        print(f"degradation: none ({degradation.get('reason', '')})")
    else:
        print(
            f"degradation: first at cycle {degradation['first_degrading_cycle']} "
            f"(tau {degradation['tau']}), session-any {degradation['baseline_pct']:.2f}% "
            f"-> {degradation['value_at_cycle_pct']:.2f}%"
        )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nwrote {args.output} ({len(rows)} questions) and {checkpoint}")


if __name__ == "__main__":
    main()
