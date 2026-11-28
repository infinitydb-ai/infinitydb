#!/usr/bin/env python3
"""What does the warm working set buy on a repeated-query workload?

The LongMemEval harness cannot answer this: every question gets a fresh store
and exactly one query, so a cache of query-independent statistics has nothing to
reuse. The workload it *does* describe is an agent asking many questions of one
growing store, so this script measures that directly.

Two modes on the same store and the same query list:

* ``cold`` — the corpus statistics and per-term document frequencies are cleared
  before every query, which is what the engine did before the cache existed
  (each recall paid SQL for corpus size, average length and every query term).
* ``warm`` — the caches survive between queries, as they do in a session.

Both modes must return identical memories; a latency win that changes results is
a regression, so the script fails loudly if they differ.
"""
from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from infinitydb.core.engine import InfinityDB  # noqa: E402

T0 = 1_700_000_000.0


def clear_caches(db: InfinityDB) -> None:
    db._window_stats_cache.clear()
    db._window_df_cache.clear()
    db._atom_stats_cache = None
    db._atom_df_cache.clear()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turns", type=int, default=400)
    parser.add_argument("--queries", type=int, default=200)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--budget-tokens", type=int, default=600)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    db = InfinityDB(":memory:")
    for index in range(args.turns):
        db.add(
            f"Caroline: I took note {index} about project{index % 37} on the clinic rota.",
            user_id="u",
            session_id=f"s{index // 50}",
            ts=T0 + index * 3600.0,
        )
    queries = [
        f"note {index} project{index % 37}"
        for index in range(0, max(1, args.turns), max(1, args.turns // args.queries))
    ][: args.queries]

    def run(cold: bool) -> tuple[list[float], list[list[str]]]:
        timings: list[float] = []
        ids: list[list[str]] = []
        for query in queries:
            if cold:
                clear_caches(db)
            started = __import__("time").perf_counter()
            result = db.recall(
                query,
                n=args.k,
                user_id="u",
                budget_tokens=args.budget_tokens,
                reinforce=False,
                include_policies=False,
                now=T0 + args.turns * 3600.0,
            )
            timings.append((__import__("time").perf_counter() - started) * 1000.0)
            ids.append([item["id"] for item in result["results"]])
        return timings, ids

    run(cold=False)  # warm the page cache and the FTS index
    cold_times, cold_ids = run(cold=True)
    warm_times, warm_ids = run(cold=False)

    mismatches = sum(1 for a, b in zip(cold_ids, warm_ids) if a != b)
    if mismatches:
        raise SystemExit(
            f"{mismatches}/{len(queries)} queries differ between cold and warm caches"
        )

    def p50(values: list[float]) -> float:
        return round(statistics.median(values), 3)

    def p95(values: list[float]) -> float:
        ordered = sorted(values)
        return round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 3)

    report = {
        "benchmark": "warm-cache",
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "workload": {
            "turns": args.turns,
            "queries": len(queries),
            "top_k": args.k,
            "budget_tokens": args.budget_tokens,
        },
        "cold": {"p50_ms": p50(cold_times), "p95_ms": p95(cold_times)},
        "warm": {"p50_ms": p50(warm_times), "p95_ms": p95(warm_times)},
        "speedup_p50": round(p50(cold_times) / p50(warm_times), 2) if p50(warm_times) else None,
        "identical_results": mismatches == 0,
    }

    print(json.dumps(report, indent=2))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
