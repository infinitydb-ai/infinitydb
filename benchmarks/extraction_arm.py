#!/usr/bin/env python3
"""Measure whether model-written facts beat verbatim turns, on the same questions.

`add(..., extractor=fn)` has existed since 1.4 with no measurement behind it: no
harness in this repository ever passed an extractor, so "hybrid extraction" was a
hook, not a result. This is the arm that closes gap 5 — and it is built to be
able to *lose*.

Two stores ingest the identical conversation, turn by turn, exactly as the
published LoCoMo harness does:

* **lexical** — the default path. Verbatim turns, no model, no network.
* **hybrid** — the same turns *plus* `extractor=fn` facts, stored by the engine
  as atoms and indexed under a ``<session>::facts`` window.
* **fused** — the same facts in a store of their own (one document per turn), so
  they are ranked against facts rather than against turns; the two rankings are
  fused by reciprocal rank fusion and every fused unit is returned as *the turn
  the fact came from*. This is the displacement repair, measured rather than
  assumed: a fact can only help here by pulling its turn into the top ``k``.

Then both answer the same questions at the same `k`, and the same evidence test
runs over what each one returned. Reported beside the win or loss: paired flips,
an exact McNemar p, extraction cost (calls, estimated tokens, wall clock) and the
per-write latency the hybrid arm adds — because a recall gain that costs a model
call on every write is a trade, not a free upgrade.

    # one-key check first (proves the endpoint, model and key)
    python -m infinitydb.extraction --check --backend openai \
        --base-url https://api.groq.com/openai/v1 --model llama-3.3-70b-versatile

    # warm the extraction cache on one conversation (paid, bounded, resumable)
    python benchmarks/extraction_arm.py --extractor groq --max-convos 1 --extract-only

    # full measured arm
    python benchmarks/extraction_arm.py --extractor groq --output benchmarks/extraction-arm-results.json

The **gate is stated before the run**: the hybrid arm must reach at least
`GATE_POINTS` more evidence recall@10 than the lexical arm on the same questions
to be worth a model call on every write. Below that it is published as a
negative result, with the numbers, the same way the budget router and the
abstention gate were.

Extraction is cached to JSONL keyed by the turn text, so scoring can be re-run
without paying twice, an interrupted run resumes, and nothing here needs a key
to exercise the plumbing (`--extractor stub`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "benchmarks"))

from locomo_local_compare import (
    DEFAULT_DATASET,
    extract_sessions,
    percentile,
)

from infinitydb.core.engine import InfinityDB
from infinitydb.extraction import openai_extractor

# Stated before any run, in points of evidence recall@10. A model call on every
# write has to buy more than noise to be recommended.
GATE_POINTS = 2.0

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GROQ_MODEL = "llama-3.3-70b-versatile"


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------


def load_dataset(path: Path, max_convos: int | None) -> tuple[list[dict[str, Any]], str]:
    if not path.exists():
        raise SystemExit(
            f"dataset not found: {path}\n"
            "LoCoMo is not vendored in this checkout. Fetch it once:\n"
            f"  curl -fsSL -o {path} "
            "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json\n"
            "(it is gitignored: the harness records its sha256 instead of committing it)"
        )
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw.decode("utf-8"))
    if max_convos is not None:
        data = data[:max_convos]
    return data, digest


def turn_texts(samples: list[dict[str, Any]]) -> list[str]:
    """The exact strings `add()` receives, deduplicated but in corpus order."""
    seen: dict[str, None] = {}
    for sample in samples:
        for _key, turns, _ts in extract_sessions(sample):
            for turn in turns:
                seen.setdefault(f"{turn['speaker']}: {turn['text']}", None)
    return list(seen)


# ---------------------------------------------------------------------------
# Extraction, cached
# ---------------------------------------------------------------------------


class ExtractionCache:
    """One JSONL row per unique turn, so a re-score costs nothing.

    The cache is keyed by a digest of the turn text and *of the extractor
    identity* (endpoint + model), so pointing the harness at a different model
    can never silently reuse another model's facts.

    Extraction is the slow part (thousands of turns), so it runs through a small
    thread pool. Hosted providers answer HTTP 429 under concurrency; those are
    retried with backoff and, if they still fail, counted as errors rather than
    aborting a run that has already been paid for.
    """

    def __init__(self, path: Path, identity: str) -> None:
        self.path = path
        self.identity = identity
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.calls = 0
        self.cache_hits = 0
        self.errors = 0
        self.input_chars = 0
        self.output_chars = 0
        self._lock = threading.Lock()
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("identity") == identity:
                    self.rows[row["key"]] = row["facts"]

    def key(self, text: str) -> str:
        return hashlib.sha256(f"{self.identity}\x00{text}".encode()).hexdigest()[:32]

    def _call_with_retry(
        self, text: str, extractor: Callable[[str], list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """Retry a 429 for as long as the provider asks, then give up loudly.

        A 429 is *not* recorded as "this turn produced no facts": caching an
        empty result for a throttled call would silently turn a rate limit into
        a missing-memory data point and poison every later score. The turn stays
        uncached, so the next run picks it up; the successes already on disk are
        kept.
        """
        delay = 2.0
        last: str = ""
        for attempt in range(self.retries + 1):
            try:
                return extractor(text)
            except (RuntimeError, ValueError, urllib.error.URLError) as exc:
                last = str(exc)
                suggested = re.search(r"try again in ([0-9.]+)\s*s", last)
                if "429" in last or "rate limit" in last.lower():
                    wait = float(suggested.group(1)) if suggested else delay
                    if attempt < self.retries:
                        time.sleep(wait + 0.25)
                        delay = min(delay * 2, 30.0)
                        continue
                break
        with self._lock:
            self.errors += 1
        raise RuntimeError(
            f"extraction failed after {self.retries + 1} attempt(s) on {text[:60]!r}: {last[:200]}"
        )

    def get_or_extract(
        self, text: str, extractor: Callable[[str], list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        key = self.key(text)
        with self._lock:
            if key in self.rows:
                self.cache_hits += 1
                return self.rows[key]
            self.calls += 1
            self.input_chars += len(text)
        facts = self._call_with_retry(text, extractor)
        with self._lock:
            for fact in facts:
                self.output_chars += len(str(fact.get("fact", "")))
            self.rows[key] = facts
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"identity": self.identity, "key": key, "facts": facts}
                    )
                    + "\n"
                )
        return facts

    retries = 5

    def warm(
        self,
        texts: list[str],
        extractor: Callable[[str], list[dict[str, Any]]],
        workers: int,
    ) -> None:
        """Extract every uncached turn once, with bounded concurrency."""
        pending = [text for text in texts if self.key(text) not in self.rows]
        self.cache_hits += len(texts) - len(pending)
        if not pending:
            return
        done = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(self.get_or_extract, text, extractor) for text in pending]
            for future in as_completed(futures):
                future.result()  # a hard failure aborts; successes are already cached
                done += 1
                if done % 200 == 0:
                    print(
                        f"  extracted {done}/{len(pending)} "
                        f"(calls {self.calls}, cached {self.cache_hits}, errors {self.errors})",
                        file=sys.stderr,
                    )

    def as_extractor(self, extractor: Callable[[str], list[dict[str, Any]]]):
        return lambda text: self.get_or_extract(text, extractor)

    @property
    def estimated_input_tokens(self) -> int:
        return math.ceil(self.input_chars / 4)

    @property
    def estimated_output_tokens(self) -> int:
        return math.ceil(self.output_chars / 4)


def stub_extractor(text: str) -> list[dict[str, Any]]:
    """A local, offline stand-in used to prove the plumbing and by CI.

    It is deliberately *not* a competitor to the real arm: it returns the turn
    with its speaker intact, which is roughly what a model does on easy turns and
    far worse on the hard ones. A report produced with this extractor is labelled
    `stub` and never quoted as a measurement.

    Note what this exposes about the engine: an extractor fact whose text is
    *identical* to the verbatim turn shares its content-derived atom id, so the
    `INSERT OR REPLACE` turns the utterance atom into a fact atom. Real models
    paraphrase, so their ids differ and both survive — but a harness that scores
    atom counts must know this, or it will blame the arm for the engine.
    """
    body = text.strip()
    if not body:
        return []
    return [{"fact": body, "category": "fact", "importance": 0.5}]


def build_extractor(spec: str, model: str, base_url: str, key_env: str):
    """Return (callable, label, identity). Refuses a hosted arm without a key."""
    if spec == "stub":
        return stub_extractor, "stub (plumbing only, not a measurement)", "stub"
    if not os.environ.get(key_env):
        raise SystemExit(
            f"{key_env} is not set.\n"
            "Add it under Settings -> Project settings -> Secrets (never in this "
            "chat), or run with --extractor stub to exercise the harness offline."
        )
    extractor = openai_extractor(model=model, base_url=base_url, api_key_env=key_env)
    identity = f"{base_url.rstrip('/')}|{model}"
    return extractor, f"{model} @ {base_url}", identity


# ---------------------------------------------------------------------------
# Ingest and score
# ---------------------------------------------------------------------------


def ingest(
    db: InfinityDB,
    sample: dict[str, Any],
    user_id: str,
    extractor: Callable[[str], list[dict[str, Any]]] | None,
    max_turns: int | None,
    extracted_only: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Add a conversation turn by turn, as the published harness does.

    ``extracted_only`` restricts *both* arms to turns that already have cached
    facts. That is what keeps a partially extracted corpus honest: the hybrid
    store never sees a turn the lexical store does not, the comparison stays
    paired, and ingest makes no API call for a turn the cache does not hold —
    counting added turns instead of source turns would walk past the extracted
    window and quietly start paying for the rest of the conversation.
    """
    turns_added = 0
    ingest_ms: list[float] = []
    now: float | None = None
    for session_key, turns, ts in extract_sessions(sample):
        start = time.perf_counter()
        for turn in turns:
            if max_turns is not None and turns_added >= max_turns:
                break
            text = f"{turn['speaker']}: {turn['text']}"
            if extracted_only is not None and text not in extracted_only:
                continue
            db.add(
                conversation=text,
                user_id=user_id,
                session_id=f"{user_id}_{session_key}",
                ts=ts,
                auto_supersede=False,
                extractor=extractor,
            )
            turns_added += 1
            if ts is not None:
                now = max(now or ts, ts)
        ingest_ms.append((time.perf_counter() - start) * 1000.0)
    totals = {
        "turn": db.conn.execute(
            "SELECT COUNT(*) FROM l1_atoms WHERE user_id = ? AND category = 'utterance'",
            (user_id,),
        ).fetchone()[0],
        "fact": db.conn.execute(
            "SELECT COUNT(*) FROM l1_atoms WHERE user_id = ? AND category IN "
            "('fact','preference','event','profile')",
            (user_id,),
        ).fetchone()[0],
        "fact_windows": db.conn.execute(
            "SELECT COUNT(*) FROM l1_turn_windows WHERE user_id = ? AND session_id LIKE '%::facts'",
            (user_id,),
        ).fetchone()[0],
    }
    return {
        "turns": turns_added,
        "atoms": totals,
        "ingest_p50_ms": round(percentile(ingest_ms, 50), 2) if ingest_ms else 0.0,
        "now": now,
    }


# ---------------------------------------------------------------------------
# The fusion arm: facts in their own channel
# ---------------------------------------------------------------------------

# Reciprocal rank fusion constant, the same 60 the engine's ``dense=`` path
# uses, so the two experiments are tuned alike and a reader can compare them.
RRF_K = 60


def ingest_facts(
    db: InfinityDB,
    sample: dict[str, Any],
    user_id: str,
    cache: ExtractionCache,
    max_turns: int | None,
    extracted_only: frozenset[str] | None,
) -> tuple[dict[str, int], list[tuple[str, str]]]:
    """Index the extracted facts in a store of their own, one document per turn.

    This exists because of *why* the in-window arm lost: the losses were
    displacement, not amnesia. If that diagnosis is right, the facts were not
    bad — they were competing for the same ten slots as the turns they came
    from. The test is therefore about placement: rank facts in a channel with
    its own corpus statistics (so a fact is not scored against 314 turn windows
    it does not resemble), then fuse the two rankings back to turn units.

    Returns the fact counts and ``(bundle_text, source_turn_text)`` pairs, which
    are how a returned fact chunk is mapped back to the turn it came from. The
    mapping is by containment on the bundle text, because recall reassembles
    chunks from stored windows and does not hand back the atom id per fact.
    """
    bundles: list[tuple[str, str]] = []
    facts_added = 0
    turns_added = 0
    for session_key, turns, ts in extract_sessions(sample):
        for turn in turns:
            if max_turns is not None and turns_added >= max_turns:
                break
            text = f"{turn['speaker']}: {turn['text']}"
            if extracted_only is not None and text not in extracted_only:
                continue
            turns_added += 1
            raw = cache.rows.get(cache.key(text)) or []
            facts = [str(item.get("fact", "")).strip() for item in raw]
            facts = [fact for fact in facts if fact]
            if not facts:
                continue
            bundle = "\n".join(facts)
            db.add(
                conversation=bundle,
                user_id=user_id,
                session_id=f"{user_id}_{session_key}::facts",
                ts=ts,
                auto_supersede=False,
            )
            bundles.append((bundle, text))
            facts_added += len(facts)
    return {"facts": facts_added, "documents": len(bundles)}, bundles


def fuse_units(
    turn_chunks: list[str],
    fact_chunks: list[str],
    bundles: list[tuple[str, str]],
    k: int,
    weight: float = 1.0,
) -> list[str]:
    """Reciprocal rank fusion of a turn ranking and a fact ranking.

    Facts are fused *as their source turn*, never as their own text: the
    evidence test is a substring of the verbatim turn, so a fact that is ranked
    high can only help by pulling its turn into the top ``k``. That is what makes
    this arm a test of placement rather than of extractor quality — a fact says
    the same thing in different words and still counts, through its turn.

    When a promoted turn is already inside a returned chunk, the score attaches
    to that chunk instead of adding a duplicate item, so the arm cannot spend a
    slot on saying the same thing twice.
    """
    scores: dict[str, float] = {}
    seen: list[str] = []

    def bump(unit: str, contribution: float) -> None:
        if unit not in scores:
            seen.append(unit)
        scores[unit] = scores.get(unit, 0.0) + contribution

    for rank, chunk in enumerate(turn_chunks):
        bump(chunk, 1.0 / (RRF_K + rank))
    for rank, chunk in enumerate(fact_chunks):
        for bundle, turn in bundles:
            if bundle and bundle in chunk:
                host = next((c for c in turn_chunks if turn in c), turn)
                bump(host, weight / (RRF_K + rank))
                break
    return sorted(seen, key=lambda unit: (-scores[unit], seen.index(unit)))[:k]


def evidence_text_map(sample: dict[str, Any]) -> dict[str, str]:
    from locomo_local_compare import normalize_answer

    out: dict[str, str] = {}
    for _key, turns, _ts in extract_sessions(sample):
        for turn in turns:
            identifier = turn.get("dia_id")
            if identifier:
                out[str(identifier)] = normalize_answer(
                    f"{turn['speaker']}: {turn['text']}"
                )
    return out


def evidence_hit(sample: dict[str, Any], qa: dict[str, Any], facts: list[str]) -> bool | None:
    """Same test the backend-parity gate uses: gold evidence text present at k.

    This is a *substring* test, so it is comparable to the published LoCoMo
    numbers — and it is blind to a paraphrase by construction. A model-written
    fact that says the same thing in different words scores zero here; that is
    why the report also carries :func:`coverage_hit` and why the gate is stated
    on this conservative metric rather than a flattering one.
    """
    from locomo_local_compare import normalize_answer

    evidence = evidence_text_map(sample)
    ids: list[str] = []
    for raw in qa.get("evidence") or []:
        ids.extend(
            part
            for part in str(raw).replace(";", " ").replace(",", " ").split()
            if part
        )
    targets = [evidence[i] for i in ids if i in evidence]
    if not targets:
        return None
    blob = normalize_answer("\n".join(f"- {fact}" for fact in facts))
    return any(target in blob for target in targets)


_MIN_TOKEN = 3


def _content_tokens(text: str) -> set[str]:
    from locomo_local_compare import normalize_answer

    return {
        token
        for token in normalize_answer(text).split()
        if len(token) >= _MIN_TOKEN
    }


COVERAGE_THRESHOLD = 0.75


def coverage_hit(
    sample: dict[str, Any],
    qa: dict[str, Any],
    facts: list[str],
    threshold: float = COVERAGE_THRESHOLD,
) -> bool | None:
    """Paraphrase-tolerant variant: is one gold turn's content in a single item?

    A question counts as covered when *some* returned memory contains at least
    ``threshold`` of one gold evidence turn's content tokens. It credits a
    third-person paraphrase that the substring test cannot see, and it is
    reported beside the substring number rather than replacing it, because it is
    not the published metric and a reader cannot compare it to 87.97%.
    """
    evidence = evidence_text_map(sample)
    ids: list[str] = []
    for raw in qa.get("evidence") or []:
        ids.extend(
            part
            for part in str(raw).replace(";", " ").replace(",", " ").split()
            if part
        )
    targets = [_content_tokens(evidence[i]) for i in ids if i in evidence]
    targets = [target for target in targets if target]
    if not targets:
        return None
    item_tokens = [_content_tokens(fact) for fact in facts]
    for target in targets:
        for tokens in item_tokens:
            if len(target & tokens) / len(target) >= threshold:
                return True
    return False


def mcnemar_exact(wins: int, losses: int) -> float:
    """Two-sided exact McNemar p over discordant pairs."""

    def comb(n: int, k: int) -> int:
        return math.comb(n, k)

    n = wins + losses
    if n == 0:
        return 1.0
    tail = sum(comb(n, i) for i in range(min(wins, losses) + 1)) / (2**n)
    return min(1.0, 2.0 * tail)


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    samples, dataset_sha = load_dataset(args.dataset, args.max_convos)
    texts = turn_texts(samples)
    if args.max_turns is not None:
        texts = texts[: args.max_turns]

    extractor, label, identity = build_extractor(
        args.extractor, args.model, args.base_url, args.key_env
    )

    cache = ExtractionCache(args.cache, identity)
    started = time.perf_counter()
    if args.no_extract:
        cache.cache_hits += sum(1 for text in texts if cache.key(text) in cache.rows)
        print("scoring from cache only (--no-extract): no API calls", file=sys.stderr)
    else:
        try:
            cache.warm(texts, extractor, args.workers)
        except RuntimeError as exc:
            if not args.allow_partial:
                raise
            print(
                f"extraction stopped early ({exc}); scoring what was extracted",
                file=sys.stderr,
            )
    extraction_s = time.perf_counter() - started
    missing = frozenset(text for text in texts if cache.key(text) not in cache.rows)
    # Every turn of the selected conversations, not just the --max-turns window:
    # the window is what we asked for, the cache is what we can actually measure.
    all_texts = turn_texts(samples)
    available = frozenset(text for text in all_texts if cache.key(text) in cache.rows)
    if args.max_turns is not None:
        available = frozenset(text for text in texts if text in available)
    if missing:
        print(
            f"partial run: {len(texts) - len(missing)}/{len(texts)} turns extracted, "
            f"{len(missing)} skipped in both arms",
            file=sys.stderr,
        )

    cost = {
        "turns": len(texts),
        "unique_turns": len(texts),
        "calls": cache.calls,
        "cache_hits": cache.cache_hits,
        "errors": cache.errors,
        "estimated_input_tokens": cache.estimated_input_tokens,
        "estimated_output_tokens": cache.estimated_output_tokens,
        "estimated_total_tokens": cache.estimated_input_tokens
        + cache.estimated_output_tokens,
        "extraction_seconds": round(extraction_s, 1),
        "workers": args.workers,
        "extraction_errors": cache.errors,
        "note": "token counts are chars/4 estimates; the endpoint's own usage is not returned by the hook",
        "facts_extracted": sum(len(v) for v in cache.rows.values()),
        "turns_extracted": len(texts) - len(missing),
        "turns_skipped": len(missing),
        "partial": bool(missing),
    }
    print(
        f"extraction: {cost['calls']} calls, {cost['cache_hits']} cached, "
        f"{cost['facts_extracted']} facts, ~{cost['estimated_total_tokens']} tokens, "
        f"{cost['extraction_seconds']} s",
        file=sys.stderr,
    )

    if args.extract_only:
        print(json.dumps(cost, indent=2))
        return 0

    if missing and not args.allow_partial:
        raise RuntimeError(
            f"{len(missing)} turn(s) were never extracted; re-run to retry them, "
            "or pass --allow-partial to score the covered turns only"
        )

    lexical = InfinityDB(db_path=":memory:")
    hybrid = InfinityDB(db_path=":memory:")
    # Third arm: facts indexed apart from the turns, fused at query time.
    facts_only = InfinityDB(db_path=":memory:")
    cached_extractor = cache.as_extractor(extractor)
    depth = max(args.top_k * 5, 50)

    questions = 0
    hits = {"lexical": 0, "hybrid": 0, "fused": 0}
    coverage_hits = {"lexical": 0, "hybrid": 0, "fused": 0}
    coverage_total = 0
    total = 0
    gains: list[dict[str, Any]] = []
    losses: list[dict[str, Any]] = []
    fused_gains: list[dict[str, Any]] = []
    fused_losses: list[dict[str, Any]] = []
    identical = 0
    recall_ms = {"lexical": [], "hybrid": [], "fused": []}
    ingest_stats: dict[str, dict[str, Any]] = {}

    for index, sample in enumerate(samples):
        user = f"xarm_{index}"
        stats_l = ingest(lexical, sample, user, None, args.max_turns, available)
        stats_h = ingest(hybrid, sample, user, cached_extractor, args.max_turns, available)
        stats_f, bundles = ingest_facts(
            facts_only, sample, user, cache, args.max_turns, available
        )
        ingest_stats[f"conversation_{index}"] = {
            "lexical": {k: v for k, v in stats_l.items() if k != "now"},
            "hybrid": {k: v for k, v in stats_h.items() if k != "now"},
            "fused": stats_f,
        }
        now = stats_l["now"]
        if now is None:
            now = stats_h["now"]

        local = 0
        for qa in sample.get("qa", []):
            if int(qa.get("category", 0)) == 5:
                continue  # unanswerable category, excluded by the published harness
            if local >= args.max_questions:
                break
            question = str(qa.get("question", "")).strip()
            if not question:
                continue
            local += 1
            questions += 1

            results: dict[str, list[str]] = {}
            for arm, db in (("lexical", lexical), ("hybrid", hybrid)):
                start = time.perf_counter()
                payload = db.recall(
                    query=question,
                    n=args.top_k,
                    user_id=user,
                    include_policies=False,
                    now=now,
                    reinforce=False,
                ).get("results", [])
                recall_ms[arm].append((time.perf_counter() - start) * 1000.0)
                results[arm] = [str(item.get("fact", "")) for item in payload]

            start = time.perf_counter()
            turn_rank = [
                str(item.get("fact", ""))
                for item in lexical.recall(
                    query=question,
                    n=depth,
                    user_id=user,
                    include_policies=False,
                    now=now,
                    reinforce=False,
                ).get("results", [])
            ]
            fact_rank = [
                str(item.get("fact", ""))
                for item in facts_only.recall(
                    query=question,
                    n=depth,
                    user_id=user,
                    include_policies=False,
                    now=now,
                    reinforce=False,
                ).get("results", [])
            ]
            results["fused"] = fuse_units(
                turn_rank, fact_rank, bundles, args.top_k, weight=args.fuse_weight
            )
            recall_ms["fused"].append((time.perf_counter() - start) * 1000.0)

            if results["lexical"] == results["hybrid"]:
                identical += 1
            hit_l = evidence_hit(sample, qa, results["lexical"])
            hit_h = evidence_hit(sample, qa, results["hybrid"])
            hit_f = evidence_hit(sample, qa, results["fused"])
            if hit_l is None or hit_h is None or hit_f is None:
                continue
            total += 1
            hits["lexical"] += int(hit_l)
            hits["hybrid"] += int(hit_h)
            hits["fused"] += int(hit_f)

            cov_l = coverage_hit(sample, qa, results["lexical"])
            cov_h = coverage_hit(sample, qa, results["hybrid"])
            cov_f = coverage_hit(sample, qa, results["fused"])
            if cov_l is not None and cov_h is not None and cov_f is not None:
                coverage_total += 1
                coverage_hits["lexical"] += int(cov_l)
                coverage_hits["hybrid"] += int(cov_h)
                coverage_hits["fused"] += int(cov_f)

            row = {
                "conversation": index,
                "question": question,
                "lexical_hit": hit_l,
                "hybrid_hit": hit_h,
            }
            if hit_h and not hit_l:
                gains.append(row)
            elif hit_l and not hit_h:
                # Is the evidence gone, or merely out-ranked? A deep recall with
                # a huge k answers that: if the gold turn is still in the store
                # and still reachable, extraction cost a ranking slot, not a
                # memory, and the fix is ranking, not the extractor.
                deep = hybrid.recall(
                    query=question,
                    n=200,
                    user_id=user,
                    include_policies=False,
                    now=now,
                    reinforce=False,
                ).get("results", [])
                row["evidence_present_when_unbounded"] = bool(
                    evidence_hit(sample, qa, [str(item.get("fact", "")) for item in deep])
                )
                losses.append(row)

            if hit_f and not hit_l:
                fused_gains.append({**row, "fused_hit": hit_f})
            elif hit_l and not hit_f:
                deep = lexical.recall(
                    query=question,
                    n=200,
                    user_id=user,
                    include_policies=False,
                    now=now,
                    reinforce=False,
                ).get("results", [])
                fused_losses.append(
                    {
                        **row,
                        "fused_hit": hit_f,
                        "evidence_present_when_unbounded": bool(
                            evidence_hit(
                                sample, qa, [str(item.get("fact", "")) for item in deep]
                            )
                        ),
                    }
                )

    if not total:
        raise SystemExit("no scorable questions: check --max-questions and --max-turns")

    recall = {arm: round(100.0 * hits[arm] / total, 2) for arm in hits}
    coverage = {
        arm: (
            round(100.0 * coverage_hits[arm] / coverage_total, 2)
            if coverage_total
            else None
        )
        for arm in coverage_hits
    }
    delta = round(recall["hybrid"] - recall["lexical"], 2)
    delta_fused = round(recall["fused"] - recall["lexical"], 2)
    p_value = mcnemar_exact(len(gains), len(losses))
    p_fused = mcnemar_exact(len(fused_gains), len(fused_losses))

    def _gate(points: float) -> dict[str, Any]:
        return {
            "required_points": GATE_POINTS,
            "delta_points": points,
            "passed": points >= GATE_POINTS,
            "note": (
                "the best extraction arm must beat the lexical arm by at least "
                f"{GATE_POINTS} points of evidence recall@10 to be worth a model "
                "call on every write; below that it ships off by default and this "
                "run is published as a negative result"
            ),
        }

    gate = _gate(delta)
    gate_fused = _gate(delta_fused)

    try:
        dataset_label = str(args.dataset.resolve().relative_to(REPO_ROOT))
    except ValueError:
        dataset_label = str(args.dataset)

    report = {
        "schema": "infinitydb-extraction-arm/1",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "dataset": dataset_label,
        "dataset_sha256": dataset_sha,
        "dataset_conversations": len(samples),
        "extractor": {
            "label": label,
            "spec": args.extractor,
            "model": None if args.extractor == "stub" else args.model,
            "base_url": None if args.extractor == "stub" else args.base_url,
            "measured": args.extractor != "stub",
            "cache": str(args.cache),
        },
        "settings": {
            "top_k": args.top_k,
            "max_conversations": args.max_convos,
            "max_questions_per_conversation": args.max_questions,
            "max_turns": args.max_turns,
            "budget_tokens": None,
            "fuse_weight": args.fuse_weight,
        },
        "cost": cost,
        "arms": {
            "lexical": {
                "description": "verbatim turns, no extractor (the default path)",
                "evidence_recall_at_k": recall["lexical"],
                "evidence_coverage_at_k": coverage["lexical"],
                "recall_p50_ms": round(percentile(recall_ms["lexical"], 50), 2),
                "recall_p95_ms": round(percentile(recall_ms["lexical"], 95), 2),
            },
            "hybrid": {
                "description": "verbatim turns plus extractor facts, same index",
                "evidence_recall_at_k": recall["hybrid"],
                "evidence_coverage_at_k": coverage["hybrid"],
                "recall_p50_ms": round(percentile(recall_ms["hybrid"], 50), 2),
                "recall_p95_ms": round(percentile(recall_ms["hybrid"], 95), 2),
            },
            "fused": {
                "description": (
                    "facts indexed in a channel of their own, fused with the turn "
                    f"ranking by reciprocal rank fusion (k={RRF_K}) and returned as "
                    "the turn each fact came from"
                ),
                "evidence_recall_at_k": recall["fused"],
                "evidence_coverage_at_k": coverage["fused"],
                "recall_p50_ms": round(percentile(recall_ms["fused"], 50), 2),
                "recall_p95_ms": round(percentile(recall_ms["fused"], 95), 2),
                "fused_gains": fused_gains,
                "fused_losses": fused_losses,
                "losses_displaced_not_lost": sum(
                    1
                    for row in fused_losses
                    if row.get("evidence_present_when_unbounded")
                ),
                "mcnemar_exact_p": round(p_fused, 6),
                "gate": gate_fused,
                "depth_per_channel": depth,
            },
        },
        "questions": total,
        "questions_with_coverage": coverage_total,
        "coverage_threshold": COVERAGE_THRESHOLD,
        "questions_scored_from": questions,
        "identical_payloads": identical,
        "gains": gains,
        "losses": losses,
        "losses_displaced_not_lost": sum(
            1 for row in losses if row.get("evidence_present_when_unbounded")
        ),
        "mcnemar_exact_p": round(p_value, 6),
        "ingest": ingest_stats,
        "gate": gate,
    }

    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(f"evidence recall@{args.top_k} on {total} questions (substring, published metric)")
    print(f"  lexical (verbatim)  {recall['lexical']:6.2f}%")
    print(f"  hybrid  (+ facts)   {recall['hybrid']:6.2f}%   delta {delta:+.2f}")
    print(f"  fused   (own channel) {recall['fused']:5.2f}%   delta {delta_fused:+.2f}")
    if coverage_total:
        print(
            f"paraphrase-tolerant coverage@{args.top_k} on {coverage_total} questions"
            f" (token coverage >= {COVERAGE_THRESHOLD})"
        )
        print(f"  lexical             {coverage['lexical']:6.2f}%")
        print(f"  hybrid              {coverage['hybrid']:6.2f}%")
        print(f"  fused               {coverage['fused']:6.2f}%")
    print(f"  paired hybrid       {len(gains)} gains / {len(losses)} losses, p={p_value:.3g}")
    print(
        f"  paired fused        {len(fused_gains)} gains / {len(fused_losses)} losses, "
        f"p={p_fused:.3g}"
    )
    print(f"  cost                {cost['calls']} calls, ~{cost['estimated_total_tokens']} tokens")
    best = max(delta, delta_fused)
    print(f"  gate ({GATE_POINTS} pts)        {'PASS' if best >= GATE_POINTS else 'FAIL'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hybrid extraction arm: do model-written facts beat verbatim turns?"
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--max-convos", type=int, default=None)
    parser.add_argument("--max-questions", type=int, default=1000, help="per conversation")
    parser.add_argument("--max-turns", type=int, default=None, help="bound a paid pilot")
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument(
        "--fuse-weight",
        type=float,
        default=1.0,
        help="weight of the fact channel in the fused arm (RRF is unweighted at 1.0)",
    )
    parser.add_argument("--extractor", choices=["groq", "stub"], default="groq")
    parser.add_argument("--model", default=GROQ_MODEL)
    parser.add_argument("--base-url", default=GROQ_BASE_URL)
    parser.add_argument("--key-env", default="GROQ_API_KEY")
    parser.add_argument(
        "--cache",
        type=Path,
        default=REPO_ROOT / "benchmarks" / ".cache" / "extraction-arm-cache.jsonl",
    )
    parser.add_argument("--workers", type=int, default=6, help="concurrent extraction calls")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="score the turns that were extracted instead of aborting on a quota stop",
    )
    parser.add_argument(
        "--no-extract",
        action="store_true",
        help="score only what is already cached; makes no API calls",
    )
    parser.add_argument("--extract-only", action="store_true", help="warm the cache, score nothing")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.key_env == "OPENAI_API_KEY" and args.base_url == GROQ_BASE_URL:
        print(
            "GROQ base URL with OPENAI_API_KEY: check you meant --key-env.",
            file=sys.stderr,
        )
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    try:
        return run(args)
    except KeyboardInterrupt:
        print("interrupted; the cache keeps what was already extracted", file=sys.stderr)
        return 130
    except RuntimeError as exc:
        print(f"extraction arm stopped: {exc}", file=sys.stderr)
        print(
            "nothing was scored and no failed turn was cached: re-run the same "
            "command to retry only the turns that are still missing",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
