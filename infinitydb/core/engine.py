"""InfinityDB - local agent memory engine.

Architecture:
- L0: Raw conversation and tool logs
- L1: Atomic facts extracted by deterministic rules
- L2: Episode graph for extracted causal and temporal relationships
- L3: Structured persona records
- L4: Tenant-scoped policies
- L5: Time-decay and access-reinforcement scoring
- L6: SHA-256 provenance records linking facts to source logs

Extraction coverage and retrieval performance depend on input and workload.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import warnings
from array import array
from collections import Counter

from infinitydb.core.budget import classify_query
from infinitydb.core.confidence import compute_corpus_idf, score_candidates_confidence
from infinitydb.core.consolidation import (
    DEFAULT_MIN_EVIDENCE,
    DEFAULT_MIN_SESSIONS,
    DEFAULT_TAU,
    consolidation_key,
    decay_value,
    is_archival_candidate,
)
from infinitydb.core.consolidation import stability_days as consolidation_stability_days
from infinitydb import format as format_contract
from infinitydb.core.layout import build_context, order_by_zone
from infinitydb.core.policy import chain_hash, parse_rules, plan_digest, policy_digest
from infinitydb.erasure import ErasureLedger
from infinitydb.hlc import HybridClock
from infinitydb.storage.engine import open_engine_store

# An unconfirmed inference decays faster than an assertion or a verified fact.
_INFERRED_STABILITY_FACTOR = 0.4


def normalise_vector(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


def _retention_entry_payload(row: Any) -> dict[str, Any]:
    """The exact body a journal row's hash covers. Write and verify share it."""
    return {
        "rule": row["rule"],
        "atom_id": row["atom_id"],
        "user_id": row["user_id"],
        "category": row["category"],
        "epistemic": row["epistemic"],
        "importance": float(row["importance"]),
        "atom_ts": float(row["atom_ts"]),
        "fact_sha256": row["fact_sha256"],
        "recorded_at": float(row["recorded_at"]),
        "plan_hash": row["plan_hash"],
        "policy_digest": row["policy_digest"],
    }


def _row_field(row: Any, name: str, default: Any = None) -> Any:
    """Read a column that a row from an older schema may not carry."""
    try:
        return row[name]
    except (IndexError, KeyError, TypeError):
        return default
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any


@dataclass
class Memory:
    """Legacy key-value memory item for backwards compatibility."""

    key: str
    content: str
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


# A chat transcript line: "Caroline: I moved to Madrid". Speaker names are short
# labels, never timestamps (which start with a digit) or URLs.
_DIALOGUE_LINE_RE = re.compile(r"^(?P<speaker>[A-Z][A-Za-z .'\-]{0,40}?)\s*:\s+(?P<text>\S.*)$")


# Relative time expressions that carry no absolute meaning on their own. The
# offset is in days; year phrases are handled separately because a year is what
# people actually answer ("2022"), not a date.
_RELATIVE_DAY_PHRASES: dict[str, int] = {
    "yesterday": -1,
    "today": 0,
    "tomorrow": 1,
    "last night": -1,
    "last week": -7,
    "next week": 7,
    "last month": -30,
    "next month": 30,
}

_NUMBER_WORDS: dict[str, int] = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "few": 3,
    "a few": 3,
    "couple": 2,
    "couple of": 2,
}


def normalise_relative_dates(text: str, ts: float) -> str:
    """Rewrite relative time expressions as absolute dates using event time.

    "last year" cannot answer a question about the year until it is anchored to
    the moment it was said. This resolves the fixed phrases below against ``ts``
    and leaves everything else alone:

        "I painted a sunrise last year"  (2023-05-08)  -> "... in 2022"
        "my sister visited yesterday"                   -> "... 2023-05-07"
        "three weeks ago I moved"                       -> "2023-04-17 I moved"

    Deliberately conservative: "the last year" and "past year" are durations,
    not points in time, and are not rewritten. Ambiguous cases ("last summer")
    are left untouched rather than guessed at. The caller's raw L0 log keeps the
    original wording, so this transform is derived data and can be rebuilt.
    """
    import calendar
    from datetime import date, datetime, timedelta, timezone

    if not isinstance(text, str) or not text:
        return text
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(float(ts)):
        return text

    day = datetime.fromtimestamp(float(ts), timezone.utc).date()
    guard = r"(?<!\bthe )(?<!\bpast )"
    out = text

    for phrase, offset in _RELATIVE_DAY_PHRASES.items():
        pattern = re.compile(guard + r"\b" + re.escape(phrase) + r"\b", re.IGNORECASE)
        out = pattern.sub(
            lambda match, days=offset: (day + timedelta(days=days)).isoformat(), out
        )

    out = re.sub(
        guard + r"\blast year\b", str(day.year - 1), out, flags=re.IGNORECASE
    )
    out = re.sub(
        guard + r"\bnext year\b", str(day.year + 1), out, flags=re.IGNORECASE
    )

    def shift_months(start: date, months: int) -> date:
        index = start.year * 12 + (start.month - 1) + months
        year, zero_based_month = divmod(index, 12)
        month = zero_based_month + 1
        return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))

    def rewrite_ago(match: "re.Match[str]") -> str:
        raw_count = (match.group(1) or "a").lower()
        unit = match.group(2).lower().rstrip("s")
        count = int(raw_count) if raw_count.isdigit() else _NUMBER_WORDS.get(raw_count, 0)
        if not count:
            return match.group(0)
        if unit == "day":
            return (day - timedelta(days=count)).isoformat()
        if unit == "week":
            return (day - timedelta(weeks=count)).isoformat()
        if unit == "month":
            return shift_months(day, -count).isoformat()
        if unit == "year":
            return str(day.year - count)
        return match.group(0)

    out = re.sub(
        r"\b(a few|couple of|\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(days?|weeks?|months?|years?)\s+ago\b",
        rewrite_ago,
        out,
        flags=re.IGNORECASE,
    )
    return out


# How far into the ranking chunk assembly reaches by default. Chunks absorb their
# neighbours, so a shallow traversal cannot see the turn that completes a multi-hop
# question, and it also returns fewer than `n` chunks — which triggers a second,
# full scoring pass to fill the remaining slots. Measured on LoCoMo @10: 3*n=30
# scores 0.8101 overall (multi-hop 0.4939), 240 scores 0.8354 (multi-hop 0.5359),
# with every category improving. Query latency falls from 27.9 ms to 16.8 ms on a
# 2,000-fact store because the top-up pass no longer runs.
_ASSEMBLY_DEPTH = 1000

# How many scored turn windows chunk assembly may see. This is the historical
# FTS5 candidate cap the published LoCoMo rows were measured with. It is applied
# to the shared ranking, so a backend that fetched a wider candidate set (the
# PostgreSQL store does, because ts_rank_cd and bm25 disagree about the order)
# is capped by the same Python scores as SQLite.
_RANKED_CANDIDATE_CAP = 400

# Turns a returned chunk may span. Neighbour windows are three turns, so 4 was the
# smallest value that could express one window; a multi-hop answer often needs the
# turn after that as well. Measured on LoCoMo @10: 4 -> 8 lifts multi-hop 0.5359 to
# 0.5952 and every other category with it, for +30% median context (963 -> 1248
# tokens). At depth 1000 the joint setting is 0.6260 for 1,426 tokens, with every
# category up again. Callers who would rather pay tokens than answer quality can set
# `budget_tokens` or pass a smaller `max_chunk_turns`.
_MAX_CHUNK_TURNS = 12

# Recency tie-break band for returned chunks. A blanket recency multiplier is
# measured-harmful here (it demotes the older sessions long-horizon questions
# ask about), but a *tie-break* is not: when two chunks are within this ratio of
# each other, the newer one is preferred. 1.0 disables the tie-break (only exact
# ties move); smaller values widen the band. Measured on LongMemEval-S
# knowledge-update ordering in benchmarks/README.md.
_RECENCY_TIE_BAND = 0.45

# The same tie-break for cross-encoder logits, which are additive rather than
# ratio-scaled: chunks whose logits are within this many nats of the chunk above
# them count as tied, and the newer one wins.
_RECENCY_CE_DELTA = 0.5

# Atoms sampled from the tenant's store to weight query terms for calibrated
# confidence. The cached corpus statistics cost one indexed read per write, not
# per query; the cap keeps a recall on a very large tenant from scanning the
# whole table on the query path.
_CONFIDENCE_CORPUS_LIMIT = 5000


# Questions that ask about a past state. The recency tie-break is skipped for
# these: "what did I use to drive" wants the superseded fact, not the newest one.
_HISTORICAL_QUERY_RE = re.compile(
    r"\b(used to|previously|formerly|originally|in the past|back then|earlier|"
    r"before|prior to|at first|first time|old|older|oldest|last time|"
    r"what did .{0,40} before|how did .{0,40} use)\b",
    re.IGNORECASE,
)


def _is_historical_query(query: str) -> bool:
    """Return True when the query asks about a superseded/earlier state."""
    return bool(_HISTORICAL_QUERY_RE.search(query or ""))


def _recency_band_order(
    items: list[dict[str, Any]],
    *,
    band: float = _RECENCY_TIE_BAND,
    ce_delta: float = _RECENCY_CE_DELTA,
) -> list[dict[str, Any]]:
    """Prefer newer items when their relevance is within a tie band.

    ``items`` arrives in descending relevance order. Consecutive items are
    near-tied when the score that ordered them is within ``band`` (a ratio, for
    lexical scores) or within ``ce_delta`` (an additive window, for
    cross-encoder logits). Near-tied runs are re-sorted newest-first; anything
    outside the band keeps its relevance order, so a clearly better chunk still
    wins. Chunks scored by different rankers never share a band.
    """
    if len(items) < 2:
        return items

    ordered: list[dict[str, Any]] = []
    group: list[dict[str, Any]] = []

    def flush() -> None:
        if len(group) > 1:
            group.sort(key=lambda item: float(item.get("ts") or 0.0), reverse=True)
        ordered.extend(group)
        group.clear()

    for item in items:
        if not group:
            group.append(item)
            continue
        lead = group[0]
        lead_ce, cur_ce = lead.get("_ce"), item.get("_ce")
        if lead_ce is not None and cur_ce is not None:
            near = (float(lead_ce) - float(cur_ce)) <= ce_delta
        elif lead_ce is None and cur_ce is None:
            lead_raw = float(lead.get("_raw") or 0.0)
            cur_raw = float(item.get("_raw") or 0.0)
            near = lead_raw > 0.0 and cur_raw >= band * lead_raw
        else:
            near = False
        if near:
            group.append(item)
        else:
            flush()
            group.append(item)
    flush()
    return ordered


class InfinityDB:
    """InfinityDB L0-L6 Brain Engine.

    Supports both in-memory and persistent SQLite with WAL mode,
    FTS5 candidate retrieval with importance and time-decay scoring, causal relation tracking,
    persona conflict resolution, enterprise policies, and cryptographic proof chains.
    """

    def __new__(
        cls,
        db_path: str = ":memory:",
        *,
        dsn: str | None = None,
        backend: str = "python",
        **_options: Any,
    ) -> "InfinityDB":
        """Return a :class:`RustBackend` when ``backend="rust"`` and built.

        The legacy Python engine is the default and the fallback: if the
        ``infinity-engine`` shared library is not built, a warning is emitted
        and the legacy engine opens the file instead.
        """
        if backend not in ("python", "rust"):
            raise ValueError("backend must be 'python' or 'rust'")
        if backend == "rust":
            if dsn is not None:
                raise ValueError(
                    "backend='rust' stores one SQLite file; it cannot use a PostgreSQL dsn"
                )
            from infinitydb.core.rust_backend import open_rust_backend

            rust = open_rust_backend(db_path)
            if rust is not None:
                return rust  # type: ignore[return-value]
            warnings.warn(
                "backend='rust' requested but the infinity-engine shared library is not "
                "built; falling back to the legacy Python engine (legacy SQLite format)",
                RuntimeWarning,
                stacklevel=2,
            )
        return super().__new__(cls)

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        dsn: str | None = None,
        tenant_id: str = "default",
        initialize: bool = True,
        auto_consolidate_every: int | None = None,
        auto_consolidate_tau: float = DEFAULT_TAU,
        writer_id: str | None = None,
        backend: str = "python",
    ) -> None:
        """Open the engine on SQLite (``db_path``) or PostgreSQL (``dsn``).

        ``db_path`` is the dependency-free default and the path every published
        number was measured on. ``dsn`` switches persistence to PostgreSQL on
        PostgreSQL 14+ (``pip install "infinitydb-ai[postgres]"``); the same
        extraction, scoring, chunk-assembly and budget-packing code runs on
        both, so a Postgres deployment is not a different ranker.

        ``tenant_id`` binds a Postgres connection to one tenant. Each tenant has
        its own schema and the connection's ``search_path`` points at it, so the
        engine's unqualified table names only ever reach that tenant's rows, and
        content-derived atom ids cannot collide with another tenant's. The SQLite
        path is deliberately single-tenant (one file is one tenant) and rejects
        any other value rather than silently ignoring it.

        ``initialize=False`` skips the one-time DDL, for callers that manage
        their own migrations.

        ``writer_id`` turns on hybrid logical clock stamps for this writer
        (``infinitydb.hlc``). ``None`` (the default) writes nothing extra, so the
        file and the published ingest timing are unchanged; set it when more than
        one process or device writes to the same logical user and the writes have
        to be ordered. Each writer needs its own distinct id: the stamp carries
        it, which is what makes a cross-writer order provable
        (``timeline()`` / ``verify_total_order()``).

        ``backend="rust"`` returns a :class:`infinitydb.core.rust_backend.RustBackend`
        backed by the compiled Rust unified engine (``rust/infinity-engine``)
        when its shared library is built. That backend implements the flat
        memory calls (``add``, ``recall``, ``put``/``get``/``delete``, ``stats``)
        over one SQLite file and raises ``NotImplementedError`` for the L0-L6
        graph features. With ``backend="python"`` (the default) this class is
        unchanged.

        ``auto_consolidate_every`` turns the consolidation pass into a schedule:
        after every N successful ``add()`` calls for a user, the engine runs
        ``consolidate(tau=auto_consolidate_tau)`` for that user itself. The
        counter lives in SQLite (``l1_write_counts``), so it survives a reopen
        instead of restarting on every process; ``None`` (the default) keeps the
        caller in charge, and nothing is written to memory or the network either
        way.
        """
        if dsn is not None and db_path != ":memory:":
            raise ValueError("pass either db_path (SQLite) or dsn (PostgreSQL), not both")
        if auto_consolidate_every is not None:
            if (
                isinstance(auto_consolidate_every, bool)
                or not isinstance(auto_consolidate_every, int)
                or auto_consolidate_every < 1
            ):
                raise ValueError("auto_consolidate_every must be a positive integer or None")
        if (
            isinstance(auto_consolidate_tau, bool)
            or not isinstance(auto_consolidate_tau, (int, float))
            or not math.isfinite(float(auto_consolidate_tau))
            or not 0.0 <= float(auto_consolidate_tau) <= 1.0
        ):
            raise ValueError("auto_consolidate_tau must be a finite number in [0, 1]")
        self.backend = "python"
        self.auto_consolidate_every = auto_consolidate_every
        self.auto_consolidate_tau = float(auto_consolidate_tau)
        # The most recent scheduled pass, so a caller can see what ran and when.
        self.last_auto_consolidation: dict[str, Any] | None = None
        # Facts refused by a SwarmACL, for a caller that wants to audit denials.
        self.denied_writes = 0
        self._store = open_engine_store(
            db_path=None if dsn is not None else db_path,
            dsn=dsn,
            tenant_id=tenant_id,
            initialize=initialize,
        )
        self.db_path = self._store.location
        self.tenant_id = self._store.tenant_id
        self._is_memory = dsn is None and db_path == ":memory:"
        self.conn = self._store.connection
        self._seq = 0
        self._last_auto_ts = 0.0
        # Stemmed token counts per turn window, keyed by the row identity. Windows
        # are immutable between writes, so this is cleared whenever turns change.
        self._window_terms: dict[int, Counter] = {}
        # (key, (idf, n_docs)) for the tenant corpus used by confidence scoring;
        # the key carries the atom count and newest timestamp so writes invalidate it.
        self._confidence_corpus_cache: (
            tuple[tuple[Any, ...], tuple[dict[str, float], int]] | None
        ) = None
        # Atom ids promoted to semantic stability by ``consolidate()``, keyed by
        # the user scope they were read for. Cleared whenever atoms or
        # consolidation state change, so a promotion is never served stale.
        self._semantic_cache: tuple[Any, set[str]] | None = None
        # Warm working set: the query-independent statistics BM25 needs, kept
        # per scope so a second query against an unchanged store pays no SQL for
        # corpus size, average length or per-term document frequency. Every
        # write clears them; a concurrent writer on another connection can make
        # them briefly stale, which shifts an IDF constant rather than a result
        # set.
        self._window_stats_cache: dict[tuple[Any, ...], tuple[int, float]] = {}
        self._window_df_cache: dict[tuple[Any, ...], int] = {}
        self._atom_stats_cache: tuple[int, float] | None = None
        self._atom_df_cache: dict[str, int] = {}

        # Refuse a file written by a newer release *before* any DDL runs, so this
        # reader cannot add tables to a format it does not understand.
        if self._store.backend_name == "sqlite":
            format_contract.guard(self.conn, path=str(self.db_path))

        self._init_schema()

        # Replay durable revocations before serving reads. A restore of an
        # older database file cannot bring a deleted user back, because the
        # write-ahead ledger lives beside the file and is not part of it.
        if self._store.backend_name == "sqlite" and not self._is_memory:
            self._reconcile_erasures()

        # Record the format this build writes, once, without touching an existing
        # stamp: a reopen must not move the file's creation time.
        if self._store.backend_name == "sqlite":
            format_contract.stamp(self.conn)
            self.conn.commit()

        # An HLC is opt-in per writer. Its last issued stamp is persisted so a
        # restart while the wall clock is behind cannot reissue a stamp that is
        # already in the file.
        self.writer_id = writer_id
        self.clock: HybridClock | None = None
        self._clock_writes = 0
        if writer_id is not None:
            row = self.conn.execute(
                "SELECT value FROM infinitydb_schema_meta WHERE key = 'hlc_state'"
            ).fetchone()
            state = json.loads(row["value"]) if row else {"node": writer_id}
            if state.get("node") != writer_id:
                raise ValueError(
                    "this file's hybrid clock belongs to writer "
                    f"{state.get('node')!r}, not {writer_id!r}: one node id per "
                    "file, or the total order stops being a total order"
                )
            self.clock = HybridClock.from_dict(state)
            # Record the writer in the format stamp too, so a reader that knows
            # nothing about HLC tables (any other language) can still say whose
            # file this is. INSERT OR IGNORE: never rewritten on a reopen.
            format_contract.stamp(self.conn, writer=writer_id)
            self.conn.commit()

        # Legacy key-value cache; SQLite remains the source of truth.
        self._legacy_memories: dict[str, Memory] = {
            row["memory_key"]: Memory(
                key=row["memory_key"],
                content=row["content"],
                created_at=row["created_at"],
            )
            for row in self.conn.execute(
                "SELECT memory_key, content, created_at FROM legacy_memories"
            )
        }

    def _init_schema(self) -> None:
        """Initialize relational tables and indices for L0-L6 layers."""
        if self._store.backend_name != "sqlite":
            # PostgresEngineStore.initialize() already created the same tables
            # with tsvector columns, identity row ids and tenant RLS.
            return
        self.conn.executescript(
            """
            -- L0: Raw conversation logs and tool offloads
            CREATE TABLE IF NOT EXISTS l0_logs (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                session_id TEXT,
                raw TEXT NOT NULL,
                metadata_json TEXT,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_l0_user_ts ON l0_logs(user_id, ts);

            -- L1: Atomic facts extracted deterministically.
            --
            -- Two clocks, deliberately separate:
            --   ts          event time - when the thing was true
            --   valid_from  the same instant, as the start of the validity interval
            --   valid_to    when a newer fact replaced it (NULL = still current)
            --   recorded_at transaction time - when this store learned it
            -- A late import and a live write of the same event therefore differ
            -- in recorded_at, which is what makes "what did we believe on date X"
            -- answerable without rewriting history.
            CREATE TABLE IF NOT EXISTS l1_atoms (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                fact TEXT NOT NULL,
                category TEXT NOT NULL,
                source_id TEXT NOT NULL,
                importance REAL NOT NULL,
                access_count INTEGER DEFAULT 0,
                ts REAL NOT NULL,
                valid_from REAL NOT NULL DEFAULT 0,
                valid_to REAL,
                recorded_at REAL NOT NULL DEFAULT 0,
                epistemic TEXT NOT NULL DEFAULT 'asserted'
            );
            CREATE INDEX IF NOT EXISTS idx_l1_user_cat ON l1_atoms(user_id, category);
            CREATE INDEX IF NOT EXISTS idx_l1_fact ON l1_atoms(fact);

            -- Indexed full-text retrieval for L1 atoms. Triggers keep the index in sync.
            CREATE VIRTUAL TABLE IF NOT EXISTS l1_atoms_fts
            USING fts5(fact, content='l1_atoms', content_rowid='rowid',
                       tokenize='unicode61 remove_diacritics 2');
            CREATE TRIGGER IF NOT EXISTS l1_atoms_fts_insert AFTER INSERT ON l1_atoms BEGIN
                INSERT INTO l1_atoms_fts(rowid, fact) VALUES (new.rowid, new.fact);
            END;
            CREATE TRIGGER IF NOT EXISTS l1_atoms_fts_delete AFTER DELETE ON l1_atoms BEGIN
                INSERT INTO l1_atoms_fts(l1_atoms_fts, rowid, fact)
                VALUES ('delete', old.rowid, old.fact);
            END;
            CREATE TRIGGER IF NOT EXISTS l1_atoms_fts_update AFTER UPDATE OF fact ON l1_atoms BEGIN
                INSERT INTO l1_atoms_fts(l1_atoms_fts, rowid, fact)
                VALUES ('delete', old.rowid, old.fact);
                INSERT INTO l1_atoms_fts(rowid, fact) VALUES (new.rowid, new.fact);
            END;

            -- Caller feedback on recall results. One row per judgement, kept
            -- separate from the atoms so learning can be added, removed or
            -- re-derived without touching memory content. `label` is +1 for
            -- "this was the memory I needed" and -1 for "this was irrelevant".
            CREATE TABLE IF NOT EXISTS recall_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                query TEXT NOT NULL,
                query_stem TEXT NOT NULL,
                atom_id TEXT NOT NULL,
                label REAL NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_feedback_user ON recall_feedback(user_id, query_stem);

            CREATE TABLE IF NOT EXISTS infinitydb_schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            -- Legacy key-value API records are durable across process restarts.
            CREATE TABLE IF NOT EXISTS legacy_memories (
                memory_key TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            -- L2: Episode Graph (Causal & Temporal edges)
            CREATE TABLE IF NOT EXISTS l2_episodes (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                cause TEXT NOT NULL,
                effect TEXT NOT NULL,
                relation TEXT NOT NULL,
                source_id TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_l2_user ON l2_episodes(user_id);

            -- L3: Dynamic Persona with Conflict Resolution
            CREATE TABLE IF NOT EXISTS l3_persona (
                user_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                confidence REAL NOT NULL,
                source_atom_id TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (user_id, key)
            );

            -- L4: Enterprise Policies and SOPs
            CREATE TABLE IF NOT EXISTS l4_policies (
                id TEXT PRIMARY KEY,
                rule TEXT NOT NULL,
                domain TEXT NOT NULL,
                priority REAL NOT NULL,
                created_at REAL NOT NULL,
                tenant_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_l4_domain ON l4_policies(domain);

            -- Explicit, auditable fact supersession. Facts remain immutable in L1.
            CREATE TABLE IF NOT EXISTS l1_atom_relations (
                old_atom_id TEXT NOT NULL,
                new_atom_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                relation TEXT NOT NULL CHECK (relation = 'supersedes'),
                created_at REAL NOT NULL,
                PRIMARY KEY (old_atom_id, new_atom_id),
                CHECK (old_atom_id <> new_atom_id)
            );
            CREATE INDEX IF NOT EXISTS idx_l1_relations_user_time
                ON l1_atom_relations(user_id, created_at);

            -- Typed relation edges, written at ingest. Lexical co-occurrence
            -- says two words appear together; an edge says *how* two things are
            -- related (works at, lives in, studied at, likes), which is what
            -- read-time traversal needs to follow without guessing. Atoms stay
            -- immutable: an edge only points at the atom that asserted it.
            CREATE TABLE IF NOT EXISTS l1_entity_edges (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                session_id TEXT,
                atom_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_l1_edges_subject
                ON l1_entity_edges(user_id, subject);
            CREATE INDEX IF NOT EXISTS idx_l1_edges_object
                ON l1_entity_edges(user_id, object);

            -- Optional dense index over turn windows. Vectors are stored
            -- normalised so cosine similarity is a dot product, and are derived
            -- data: they can be rebuilt from the turn text at any time.
            CREATE TABLE IF NOT EXISTS l2_vectors (
                model TEXT NOT NULL,
                window_rowid INTEGER NOT NULL,
                dim INTEGER NOT NULL,
                vec BLOB NOT NULL,
                PRIMARY KEY (model, window_rowid)
            );

            -- Turn context: one row per dialogue turn, holding the turn and its
            -- immediate neighbours in the same session. Recall scores this window
            -- (a follow-up turn often only makes sense next to the turn before
            -- it) and resolves hits back to exact turns for rendering.
            CREATE TABLE IF NOT EXISTS l1_turn_windows (
                atom_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                session_id TEXT,
                seq INTEGER NOT NULL,
                turn_text TEXT NOT NULL,
                window_text TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_l1_windows_user_seq
                ON l1_turn_windows(user_id, session_id, seq);
            CREATE VIRTUAL TABLE IF NOT EXISTS l1_turn_windows_fts
            USING fts5(window_text, content='l1_turn_windows', content_rowid='rowid',
                       tokenize='porter unicode61 remove_diacritics 2');
            CREATE TRIGGER IF NOT EXISTS l1_turn_windows_fts_insert AFTER INSERT ON l1_turn_windows BEGIN
                INSERT INTO l1_turn_windows_fts(rowid, window_text)
                VALUES (new.rowid, new.window_text);
            END;
            CREATE TRIGGER IF NOT EXISTS l1_turn_windows_fts_delete AFTER DELETE ON l1_turn_windows BEGIN
                INSERT INTO l1_turn_windows_fts(l1_turn_windows_fts, rowid, window_text)
                VALUES ('delete', old.rowid, old.window_text);
            END;
            CREATE TRIGGER IF NOT EXISTS l1_turn_windows_fts_update AFTER UPDATE OF window_text ON l1_turn_windows BEGIN
                INSERT INTO l1_turn_windows_fts(l1_turn_windows_fts, rowid, window_text)
                VALUES ('delete', old.rowid, old.window_text);
                INSERT INTO l1_turn_windows_fts(rowid, window_text)
                VALUES (new.rowid, new.window_text);
            END;

            -- L6: Cryptographic Proof Chain linking atoms to raw logs
            CREATE TABLE IF NOT EXISTS l6_proof (
                atom_id TEXT PRIMARY KEY,
                hash TEXT NOT NULL,
                source_log_id TEXT NOT NULL,
                raw_snippet TEXT NOT NULL,
                char_start INTEGER,
                char_end INTEGER,
                ts REAL NOT NULL
            );

            -- Hybrid logical clock stamps, written only when the engine was
            -- opened with a ``writer_id``. Separate from l1_atoms so the atom row
            -- and its L6 proof stay byte-identical with and without a clock, and
            -- so an older file needs no column migration to gain one. The UNIQUE
            -- index is the invariant: two writes can never share a stamp, because
            -- the stamp carries the writer's id and a writer's counter only moves
            -- forward.
            CREATE TABLE IF NOT EXISTS l1_clocks (
                atom_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                writer TEXT NOT NULL,
                stamp TEXT NOT NULL,
                UNIQUE (user_id, stamp)
            );
            CREATE INDEX IF NOT EXISTS idx_l1_clocks_user_stamp
                ON l1_clocks(user_id, stamp);

            -- Tier 3 consolidation state. One row per atom a consolidation
            -- pass has touched: ``canonical_id = atom_id`` for a canonical
            -- atom, and a different id for a duplicate folded into it.
            -- Recall excludes a row when it is a folded duplicate or archived.
            -- Nothing here mutates ``l1_atoms`` or ``l6_proof``: the atom and
            -- its provenance record stay byte-identical, which is what keeps
            -- ``get_proof()`` verifying after consolidation.
            CREATE TABLE IF NOT EXISTS l1_consolidation (
                atom_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                canonical_id TEXT NOT NULL,
                evidence_count INTEGER NOT NULL DEFAULT 1,
                session_count INTEGER NOT NULL DEFAULT 1,
                valid_from REAL NOT NULL DEFAULT 0,
                valid_to REAL NOT NULL DEFAULT 0,
                semantic INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_l1_consolidation_user
                ON l1_consolidation(user_id, semantic, archived);
            CREATE INDEX IF NOT EXISTS idx_l1_consolidation_canonical
                ON l1_consolidation(canonical_id);

            -- L5 retention journal. One row per atom a retention policy
            -- purged: which rule fired, when, and the SHA-256 of the fact that
            -- was removed. Deliberately not the fact itself — a journal that
            -- kept a copy of what was forgotten would defeat the purge. The
            -- row is the audit trail, not the memory.
            --
            -- Rows are hash-chained: ``entry_hash`` covers the row's fields and
            -- the previous row's hash, so editing or removing a line breaks
            -- every link after it. ``plan_hash`` binds the line to the exact
            -- plan a human approved, and ``policy_digest`` to the policy text
            -- that was in force, so neither can be re-described later.
            CREATE TABLE IF NOT EXISTS l5_retention_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule TEXT NOT NULL,
                atom_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                category TEXT NOT NULL,
                epistemic TEXT NOT NULL,
                importance REAL NOT NULL,
                atom_ts REAL NOT NULL,
                fact_sha256 TEXT NOT NULL,
                recorded_at REAL NOT NULL,
                plan_hash TEXT NOT NULL DEFAULT '',
                policy_digest TEXT NOT NULL DEFAULT '',
                prev_hash TEXT NOT NULL DEFAULT '',
                entry_hash TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_l5_retention_user
                ON l5_retention_log(user_id, recorded_at);

            -- Merged L0 provenance: every evidence pointer that supports a
            -- canonical atom, including the canonical's own. The raw log rows
            -- and the per-atom L6 chains are untouched; this table only records
            -- which of them said the same thing.
            CREATE TABLE IF NOT EXISTS l1_consolidation_evidence (
                atom_id TEXT NOT NULL,
                source_atom_id TEXT NOT NULL,
                source_log_id TEXT NOT NULL,
                ts REAL NOT NULL,
                PRIMARY KEY (atom_id, source_atom_id)
            );
            CREATE INDEX IF NOT EXISTS idx_l1_consolidation_evidence_log
                ON l1_consolidation_evidence(source_log_id);

            -- Procedural memory: an atom that stores how to do something, kept
            -- beside its L1 row so it carries the same L6 proof. ``steps_json``
            -- is an ordered JSON array of strings, not prose, so a cheap model
            -- can replay it instead of re-deriving it.
            CREATE TABLE IF NOT EXISTS l1_procedures (
                atom_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                trigger_pattern TEXT NOT NULL,
                steps_json TEXT NOT NULL,
                success_count INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_l1_procedures_user
                ON l1_procedures(user_id, success_count);

            -- Outcome log behind reinforce(): append-only, so an atom's
            -- epistemic state is always recoverable from what happened to it.
            CREATE TABLE IF NOT EXISTS l1_outcomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                atom_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                success INTEGER NOT NULL,
                epistemic_after TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_l1_outcomes_user
                ON l1_outcomes(user_id, ts);

            -- Automatic-consolidation schedule, per user scope. It lives in the
            -- database rather than in the process, so reopening a store resumes
            -- the count instead of restarting it.
            CREATE TABLE IF NOT EXISTS l1_write_counts (
                user_id TEXT PRIMARY KEY,
                write_count INTEGER NOT NULL DEFAULT 0,
                last_consolidated_at REAL
            );
            """
        )
        # Migrate existing L4 policy tables without changing legacy global policies.
        policy_columns = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(l4_policies)")
        }
        if "tenant_id" not in policy_columns:
            self.conn.execute("ALTER TABLE l4_policies ADD COLUMN tenant_id TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_l4_tenant_priority "
            "ON l4_policies(tenant_id, priority DESC)"
        )

        # The window index is porter-stemmed; rebuild it once if an earlier
        # build of this table used unstemmed tokens.
        windows_version = self.conn.execute(
            "SELECT value FROM infinitydb_schema_meta WHERE key = 'l1_turn_windows_fts_version'"
        ).fetchone()
        if windows_version is None:
            self.conn.execute("DROP TABLE IF EXISTS l1_turn_windows_fts")
            self.conn.execute(
                """CREATE VIRTUAL TABLE l1_turn_windows_fts
                   USING fts5(window_text, content='l1_turn_windows', content_rowid='rowid',
                              tokenize='porter unicode61 remove_diacritics 2')"""
            )
            self.conn.execute("INSERT INTO l1_turn_windows_fts(l1_turn_windows_fts) VALUES ('rebuild')")
            self.conn.execute(
                "INSERT INTO infinitydb_schema_meta(key, value) VALUES (?, ?)",
                ("l1_turn_windows_fts_version", "1"),
            )

        # Build the FTS index once for databases created before FTS was introduced.
        # Triggers maintain it transactionally for all subsequent writes/deletes.
        fts_version = self.conn.execute(
            "SELECT value FROM infinitydb_schema_meta WHERE key = 'l1_atoms_fts_version'"
        ).fetchone()
        if fts_version is None:
            self.conn.execute("INSERT INTO l1_atoms_fts(l1_atoms_fts) VALUES ('rebuild')")
            self.conn.execute(
                "INSERT INTO infinitydb_schema_meta(key, value) VALUES (?, ?)",
                ("l1_atoms_fts_version", "1"),
            )
        self.conn.commit()

        # Bi-temporal columns, transaction time, the epistemic field and the
        # wider relation CHECK are added in place, so an existing database picks
        # them up on open instead of needing a rebuild.
        self._migrate_sprint3_schema()

    def _migrate_sprint3_schema(self) -> None:
        """Idempotent in-place migration to the Sprint 3 schema."""
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(l1_atoms)")}
        for name, ddl in (
            ("valid_from", "REAL NOT NULL DEFAULT 0"),
            ("valid_to", "REAL"),
            ("recorded_at", "REAL NOT NULL DEFAULT 0"),
            ("epistemic", "TEXT NOT NULL DEFAULT 'asserted'"),
        ):
            if name not in columns:
                self.conn.execute(f"ALTER TABLE l1_atoms ADD COLUMN {name} {ddl}")

        # A row written before there were two clocks can only be attributed the
        # one time it carries. Guessing anything else would be inventing history.
        self.conn.execute("UPDATE l1_atoms SET valid_from = ts WHERE valid_from = 0")
        self.conn.execute("UPDATE l1_atoms SET recorded_at = ts WHERE recorded_at = 0")

        relation_sql = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='l1_atom_relations'"
        ).fetchone()
        if relation_sql is None or "caused_by" in (relation_sql["sql"] or ""):
            return
        # SQLite cannot widen a CHECK constraint, so the table is rebuilt. Rows
        # are copied verbatim; this is a schema change, not a rewrite of history.
        self.conn.executescript(
            """
            DROP INDEX IF EXISTS idx_l1_relations_user_time;
            ALTER TABLE l1_atom_relations RENAME TO l1_atom_relations_legacy;
            CREATE TABLE l1_atom_relations (
                old_atom_id TEXT NOT NULL,
                new_atom_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                relation TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (old_atom_id, new_atom_id),
                CHECK (old_atom_id <> new_atom_id),
                CHECK (relation IN ('supersedes', 'caused_by', 'part_of', 'requires_skill'))
            );
            CREATE INDEX IF NOT EXISTS idx_l1_relations_user_time
                ON l1_atom_relations(user_id, created_at);
            INSERT OR IGNORE INTO l1_atom_relations
                (old_atom_id, new_atom_id, user_id, relation, created_at)
            SELECT old_atom_id, new_atom_id, user_id, relation, created_at
            FROM l1_atom_relations_legacy;
            DROP TABLE l1_atom_relations_legacy;
            """
        )

        self.conn.commit()

    @staticmethod
    def _sha256(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    @lru_cache(maxsize=32768)
    def _stem(token: str) -> str:
        """Conservative suffix stripping, mirroring the index's porter tokens.

        Full Porter is not reimplemented here; these rules cover the
        plural/gerund/past forms that otherwise split "walks" from "walking"
        in a question/answer pair. The function is pure and called once per
        token per candidate fact, so it is memoised: a recall over 200
        candidates otherwise re-stems the same few hundred vocabulary words
        tens of thousands of times (measured: 42,100 calls for 20 recalls).
        """
        if len(token) > 4 and token.endswith("ies"):
            return token[:-3] + "y"
        if len(token) > 5 and token.endswith(("sses", "shes", "ches", "xes")):
            return token[:-2]
        if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
            return token[:-1]
        if len(token) > 5 and token.endswith("ing"):
            return token[:-3]
        if len(token) > 4 and token.endswith("ed"):
            return token[:-2]
        return token

    @classmethod
    def _fts_match_terms(cls, terms: list[str]) -> list[str]:
        """Build FTS5 query atoms that tolerate inflection mismatches.

        The atom index is tokenised with `unicode61` and no stemmer, so a query
        for "work" does not match a stored "works at the hospital" — the exact
        failure a caller hits when asking a natural question. The turn-window
        index is porter-stemmed, but atoms are not, so the match string has to
        carry the variants itself. Prefix atoms (``"work"*``) cover the stored
        inflections, and the stemmed form is added for irregular plural and
        gerund pairs that a prefix cannot bridge. Precision is not lost: the
        Python scorer still ranks on exact stemmed overlap.
        """
        atoms: list[str] = []
        seen: set[str] = set()
        for term in terms:
            if not term:
                continue
            variants = [term]
            stem = cls._stem(term)
            if stem != term:
                variants.append(stem)
            for variant in variants:
                escaped = variant.replace('"', '""')
                exact = f'"{escaped}"'
                if exact not in seen:
                    seen.add(exact)
                    atoms.append(exact)
                # Prefix matching only for terms long enough to stay selective;
                # three-letter prefixes such as "art" match far too much.
                if len(variant) >= 4:
                    prefix = f'"{escaped}"*'
                    if prefix not in seen:
                        seen.add(prefix)
                        atoms.append(prefix)
        return atoms

    # -------------------------------------------------------------------------
    # Legacy Key-Value Compatibility (Passes existing tests)
    # -------------------------------------------------------------------------
    @staticmethod
    def _dialogue_units(conversation: str) -> list[tuple[str | None, str, int]]:
        """Split a transcript into (speaker, text, absolute offset) units.

        Only used when every non-empty line is ``Speaker: utterance``; anything
        else (prose, tool logs, mixed text) is returned as one anonymous unit so
        the previous extraction behaviour is preserved.
        """
        units: list[tuple[str | None, str, int]] = []
        offset = 0
        non_empty = 0
        for raw_line in conversation.splitlines(keepends=True):
            line = raw_line.rstrip("\r\n")
            if line.strip():
                non_empty += 1
                match = _DIALOGUE_LINE_RE.match(line)
                if match:
                    units.append(
                        (
                            match.group("speaker").strip(),
                            match.group("text"),
                            offset + match.start("text"),
                        )
                    )
            offset += len(raw_line)
        if non_empty and len(units) == non_empty:
            return units
        return [(None, conversation, 0)]

    def _document_frequency(self, term: str) -> int:
        """Number of indexed atoms containing ``term`` (for IDF weighting)."""
        cached = self._atom_df_cache.get(term)
        if cached is None:
            cached = self._store.atom_document_frequency(term)
            self._atom_df_cache[term] = cached
        return cached

    def _average_fact_tokens(self) -> float:
        return self._store.atom_corpus_stats()[1]

    def _corpus_stats(self) -> tuple[int, float]:
        """Atom count and mean fact length in words, in one round trip.

        BM25 needs both, and they were being fetched as two separate queries on
        every recall. One statement returns the pair; the values are used only
        for normalisation, so a concurrent writer can only shift the constant
        slightly within a single ranking,         exactly as the two-query form could.
        """
        if self._atom_stats_cache is None:
            self._atom_stats_cache = self._store.atom_corpus_stats()
        return self._atom_stats_cache

    def put(self, key: str, content: str) -> Memory:
        """Atomically persist a legacy key-value item and its L0-L6 record."""
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key cannot be empty")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content cannot be empty")
        memory = Memory(key=key, content=content)
        with self.conn:
            # Call the internal writer directly: nested sqlite3 connection
            # context managers can commit independently and break atomicity.
            self._add(f"Memory key {key}: {content}", user_id="legacy")
            self.conn.execute(
                """
                INSERT INTO legacy_memories (memory_key, content, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(memory_key) DO UPDATE SET
                    content = excluded.content,
                    created_at = excluded.created_at
                """,
                (memory.key, memory.content, memory.created_at),
            )
        self._legacy_memories[key] = memory
        return memory

    def get(self, key: str) -> Memory | None:
        """Retrieve a legacy key-value item from the authoritative SQLite store."""
        row = self.conn.execute(
            "SELECT memory_key, content, created_at FROM legacy_memories WHERE memory_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            self._legacy_memories.pop(key, None)
            return None
        memory = Memory(key=row["memory_key"], content=row["content"], created_at=row["created_at"])
        self._legacy_memories[key] = memory
        return memory

    def delete(self, key: str) -> bool:
        """Atomically delete a legacy key-value item."""
        with self.conn:
            cursor = self.conn.execute(
                "DELETE FROM legacy_memories WHERE memory_key = ?", (key,)
            )
        self._legacy_memories.pop(key, None)
        return cursor.rowcount > 0

    def __len__(self) -> int:
        return int(self.conn.execute(
            "SELECT count(*) FROM legacy_memories"
        ).fetchone()[0])

    # -------------------------------------------------------------------------
    # Core L0-L6 Engine API
    # -------------------------------------------------------------------------
    def add(
        self,
        conversation: str,
        user_id: str = "default",
        session_id: str | None = None,
        importance: float = 0.9,
        ts: float | None = None,
        auto_supersede: bool = True,
        extractor: Any = None,
        normalise_dates: bool = False,
        recorded_at: float | None = None,
        acl: Any = None,
        agent_roles: list[str] | None = None,
    ) -> str:
        """Atomically ingest one conversation across all memory layers.

        ``ts`` is the Unix time the conversation happened (default: now). Pass it
        when importing history so recall(as_of=...) and decay use event time.
        ``auto_supersede`` marks an older single-valued fact (location, role,
        employer, identity, budget) as superseded when a newer one arrives.

        ``extractor`` is an optional callable ``extractor(text) -> [facts]`` for
        callers that want model-written facts (an LLM, a fine-tuned tagger, a
        batch pipeline). Each fact is a dict with ``fact`` (required), and
        optional ``category``, ``importance`` and ``speaker``. The engine keeps
        zero dependencies: the caller supplies the callable. Without one,
        ingestion stays fully deterministic and offline.

        ``normalise_dates`` resolves relative expressions ("last year", "three
        days ago") into absolute dates using ``ts`` before extraction. Off by
        default: measured on LoCoMo it cost 0.0024 evidence recall (0.7771 vs
        0.7795) because the rewritten tokens change BM25 statistics, while fixing
        reader answers about dates. That trade is the caller's to make.

        ``recorded_at`` is transaction time: when this store learned the fact.
        It defaults to wall-clock now, which is correct for a live write, and
        should be set explicitly when importing history so
        ``recall(as_of=..., recorded_before=...)`` can separate "when it was
        true" from "when we found out".

        ``acl`` and ``agent_roles`` apply a write policy: when both are given,
        every extracted fact is offered to ``acl.acl_write(agent_roles, category)``
        and refused facts are neither stored nor indexed. ``acl`` is any object
        with ``acl_read``/``acl_write`` (see ``infinitydb.crypto.sovereign``), so
        the core keeps no dependency on it. Refusals are counted in
        ``denied_writes`` rather than raising, so a multi-agent writer can store
        the facts it is allowed to store.
        """
        with self.conn:
            log_id = self._add(
                conversation=conversation,
                user_id=user_id,
                session_id=session_id,
                importance=importance,
                ts=ts,
                auto_supersede=auto_supersede,
                extractor=extractor,
                normalise_dates=normalise_dates,
                recorded_at=recorded_at,
                acl=acl,
                agent_roles=agent_roles,
            )
        self._maybe_auto_consolidate(user_id)
        return log_id

    def _maybe_auto_consolidate(self, user_id: str) -> dict[str, Any] | None:
        """Run a scheduled consolidation pass when this write hit the interval.

        The count is per user scope and persisted, and the trigger is
        ``count % auto_consolidate_every == 0``, so the schedule is reproducible
        across reopens. ``consolidate()`` is idempotent, which is what makes a
        second pass at the same count produce the same rows rather than drift.
        """
        if not self.auto_consolidate_every:
            return None
        if self._store.backend_name != "sqlite":
            # Consolidation is SQLite-only today; scheduling it elsewhere would
            # fail after the write had already succeeded.
            return None
        with self.conn:
            self.conn.execute(
                """INSERT INTO l1_write_counts (user_id, write_count, last_consolidated_at)
                   VALUES (?, 1, NULL)
                   ON CONFLICT(user_id) DO UPDATE SET write_count = write_count + 1""",
                (user_id,),
            )
            row = self.conn.execute(
                "SELECT write_count FROM l1_write_counts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        count = int(row["write_count"])
        if count % self.auto_consolidate_every != 0:
            return None
        report = self.consolidate(user_id=user_id, tau=self.auto_consolidate_tau)
        with self.conn:
            self.conn.execute(
                "UPDATE l1_write_counts SET last_consolidated_at = ? WHERE user_id = ?",
                (time.time(), user_id),
            )
        self.last_auto_consolidation = report
        return report

    def _add(
        self,
        conversation: str,
        user_id: str = "default",
        session_id: str | None = None,
        importance: float = 0.9,
        ts: float | None = None,
        auto_supersede: bool = True,
        extractor: Any = None,
        normalise_dates: bool = False,
        recorded_at: float | None = None,
        acl: Any = None,
        agent_roles: list[str] | None = None,
    ) -> str:
        """Ingest raw conversation or tool log into L0-L6 Brain pipeline.

        Executes deterministic rule-based extraction without an LLM call, constructs causal
        edges, updates persona profile with conflict auto-resolution, and links
        cryptographic proof records.
        """
        if not isinstance(conversation, str) or not conversation.strip():
            raise ValueError("conversation cannot be empty")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id cannot be empty")
        if not isinstance(importance, (int, float)) or isinstance(importance, bool):
            raise TypeError("importance must be a number between 0 and 1")
        if not 0.0 <= float(importance) <= 1.0:
            raise ValueError("importance must be between 0 and 1")
        if extractor is not None and not callable(extractor):
            raise TypeError("extractor must be a callable or None")

        # New evidence can change what is promotable, so the promoted-atom set
        # is re-read on the next recall rather than served from cache, and the
        # warm statistics are stale the moment a row is written.
        self._semantic_cache = None
        self._window_stats_cache.clear()
        self._window_df_cache.clear()
        self._atom_stats_cache = None
        self._atom_df_cache.clear()

        if ts is None:
            # Keep successive event times strictly increasing even when the OS
            # clock has coarse resolution, so two memories written in the same
            # tick can still be ordered and as_of recall is deterministic.
            now = max(time.time(), self._last_auto_ts + 1e-5)
            self._last_auto_ts = now
        else:
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
                raise ValueError("ts must be a finite Unix timestamp")
            now = float(ts)
        if recorded_at is None:
            recorded = time.time()
        else:
            if (
                isinstance(recorded_at, bool)
                or not isinstance(recorded_at, (int, float))
                or not math.isfinite(float(recorded_at))
            ):
                raise ValueError("recorded_at must be a finite Unix timestamp or None")
            recorded = float(recorded_at)
        self._seq += 1
        log_id = f"L0_{self._sha256(conversation + str(now) + str(self._seq))[:16]}"

        # L0: Persist raw log
        self.conn.execute(
            "INSERT INTO l0_logs VALUES (?, ?, ?, ?, ?, ?)",
            (log_id, user_id, session_id or "", conversation, "{}", now),
        )

        # L1 onward sees absolute dates. "last year" is a duration-free reference
        # that means nothing without the event time, and a later question about
        # the year can never match the phrase: the reader answered "Last year."
        # where the gold answer was "2022". The raw L0 log above keeps the
        # original wording, so this is derived data, not a rewrite of the record.
        # Conservative by design: "the last year" and "past year" are durations
        # and are left alone.
        if normalise_dates:
            conversation = normalise_relative_dates(conversation, now)

        # L1: Deterministic Zero-LLM Fact Extraction (Regex & Semantic Patterns)
        # Lead-in phrases are case-insensitive via scoped (?i:...); captured values are not,
        # so "I'm so tired" is NOT an identity fact, while "I'm Maria" is.
        patterns: list[tuple[str, str, float]] = [
            (r"(?i:I am|I['\u2019]m|my name is)\s+([A-Z][a-zA-Z0-9_\-]*(?:\s+[A-Z][a-zA-Z0-9_\-]*)*)", "identity", 0.95),
            (r"(?i:I work as|my role is|I am an?|I['\u2019]m an?)\s+(?!(?i:bit|little|lot|few|big|huge|fan|bad|good|great|real|total|very|so|kind|sort)\b)([^.,\n]+)", "role", 0.90),
            (r"(?i:I work (?:at|for)|I['\u2019]m working (?:at|for)|I joined|I am employed (?:at|by))\s+([^.,\n]+)", "employer", 0.90),
            (r"(?i:I prefer|I like|I love|I use|my preference is)\s+([^.,\n]+)", "preference", 0.92),
            (r"(?i:I hate|I dislike|I avoid|never use)\s+([^.,\n]+)", "dislike", 0.88),
            (r"(?i:my budget is|budget of|budget:\s*)\s*([$\u20ac\u00a3\u00a5]?[0-9,]+(?:\s*[kKmMbB])?)", "budget", 0.94),
            (r"(?i:I live in|I am living in|I['\u2019]m living in|I['\u2019]m based in|based in|located in|I moved to|I['\u2019]ve moved to|I relocated to)\s+([^.,\n]+)", "location", 0.85),
            # Third-person phrasing about the person the store is about ("User relocated
            # to Berlin"). Without these, the same fact stated as "I moved to Lisbon" and
            # "User is based in Munich" landed in different categories, so the
            # single-valued rules never saw a conflict and no contradiction was recorded.
            # The subject is required and limited to "user" on purpose: bare "moved to"
            # would swallow "the team moved to a new office" and supersede a real home.
            # "based in" / "located in" are already covered above without a subject.
            (r"(?i:(?:the )?user (?:has |had )?(?:moved|relocated|settled|resettled) (?:to|in)|(?:the )?user (?:now )?(?:lives|resides|lived|resided) in|(?:the )?user is (?:now )?living in)\s+([^.,\n]+)", "location", 0.82),
            (r"(?i:(?:the )?user (?:works|worked|is working) (?:at|for)|(?:the )?user (?:has )?joined)\s+([^.,\n]+)", "employer", 0.84),
            (r"(?i:(?:the )?user's (?:role|job|title|position) is)\s+([^.,\n]+)", "role", 0.86),
            (r"(?i:our goal is|aiming to|target is|deadline is)\s+([^.,\n]+)", "goal", 0.91),
            (r"(?i:must comply with|required to|constraint:\s*)\s+([^.,\n]+)", "constraint", 0.95),
            (r"(?i:my (?:sister|brother|mother|father|mom|dad|wife|husband|partner|daughter|son|friend|colleague|boss|manager))\s+(?i:lives in|works (?:at|for)|moved to|is based in)\s+([^.,\n]+)", "relation", 0.80),
        ]

        extracted_atoms = []
        # (atom id, turn text) for every dialogue turn, used to maintain the
        # neighbour-window index below.
        dialogue_turns: list[tuple[str, str]] = []
        for speaker, text, base_start in self._dialogue_units(conversation):
            unit_atoms: list[tuple[str, str, float, int, int]] = []
            for pat, cat, weight in patterns:
                for match in re.finditer(pat, text):
                    raw_fact = match.group(0)
                    leading = len(raw_fact) - len(raw_fact.lstrip())
                    fact = raw_fact.strip()
                    start_idx = base_start + match.start() + leading
                    unit_atoms.append(
                        (fact, cat, weight, start_idx, start_idx + len(fact))
                    )

            if speaker:
                # A chat turn is already an atomic, speaker-attributed memory. Keep
                # the turn verbatim so its L6 proof range stays exact instead of
                # storing a pronoun-only fragment that loses who said it.
                stripped = text.strip()
                if stripped:
                    text_start = base_start + (len(text) - len(text.lstrip()))
                    unit_atoms.insert(
                        0, (stripped, "utterance", 0.82, text_start, text_start + len(stripped))
                    )
            elif not unit_atoms:
                # Fallback for prose input: sentences with no recognised pattern.
                for sentence_match in re.finditer(r"[^.!?\n]+", text):
                    raw_sentence = sentence_match.group(0)
                    leading_whitespace = len(raw_sentence) - len(raw_sentence.lstrip())
                    fact = raw_sentence.strip()
                    if len(fact) <= 8:
                        continue
                    start_idx = base_start + sentence_match.start() + leading_whitespace
                    unit_atoms.append((fact, "general", 0.75, start_idx, start_idx + len(fact)))
                    if len(unit_atoms) == 3:
                        break

            for fact, cat, weight, start_idx, end_idx in unit_atoms:
                atom_id = f"L1_{self._sha256(log_id + fact)[:16]}"
                extracted_atoms.append((atom_id, fact, cat, weight, start_idx, end_idx))
                if cat == "utterance" and speaker:
                    dialogue_turns.append((atom_id, f"{speaker}: {fact}"))

        # Optional model-written facts. They are stored as atoms like any other
        # fact, and additionally indexed under a ``::facts`` session so recall
        # can return them without them being mistaken for dialogue turns.
        extractor_turns: list[tuple[str, str]] = []
        if extractor is not None:
            for item in self._run_extractor(extractor, conversation):
                fact = item["fact"]
                cat = item["category"]
                weight = item["importance"]
                atom_id = f"L1_{self._sha256(log_id + fact)[:16]}"
                # A model-written fact is usually a paraphrase, so its offsets are
                # only meaningful when it happens to occur verbatim. -1 marks
                # "this fact was written by the extractor, not copied from text".
                pos = conversation.find(fact)
                if pos >= 0:
                    extracted_atoms.append(
                        (atom_id, fact, cat, weight, pos, pos + len(fact))
                    )
                else:
                    extracted_atoms.append((atom_id, fact, cat, weight, -1, -1))
                if cat in ("fact", "preference", "event", "profile"):
                    extractor_turns.append((atom_id, fact))

        # Role-based write filtering. Refused facts are dropped before the atom
        # loop, and from the turn lists, so neither the atom nor a window that
        # would expose it is created.
        if acl is not None and agent_roles is not None:
            kept_atoms = []
            for entry in extracted_atoms:
                if acl.acl_write(agent_roles, entry[2]):
                    kept_atoms.append(entry)
                else:
                    self.denied_writes += 1
            if len(kept_atoms) != len(extracted_atoms):
                kept_ids = {entry[0] for entry in kept_atoms}
                extracted_atoms = kept_atoms
                dialogue_turns = [
                    turn for turn in dialogue_turns if turn[0] in kept_ids
                ]
                extractor_turns = [
                    turn for turn in extractor_turns if turn[0] in kept_ids
                ]

        for atom_id, fact, cat, weight, start_idx, end_idx in extracted_atoms:
            # Store L1 Atom
            self.conn.execute(
                """
                INSERT OR REPLACE INTO l1_atoms
                (id, user_id, fact, category, source_id, importance, access_count, ts,
                 valid_from, valid_to, recorded_at, epistemic)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, ?, 'asserted')
                """,
                (
                    atom_id,
                    user_id,
                    fact,
                    cat,
                    log_id,
                    weight * float(importance),
                    now,
                    now,
                    recorded,
                ),
            )

            # L6: Cryptographic Proof Record
            proof_hash = self._sha256(fact + log_id)
            snippet = (
                conversation[max(0, start_idx - 20) : min(len(conversation), end_idx + 20)]
                if start_idx >= 0
                else fact
            )
            self.conn.execute(
                """
                INSERT OR REPLACE INTO l6_proof
                (atom_id, hash, source_log_id, raw_snippet, char_start, char_end, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (atom_id, proof_hash, log_id, snippet, start_idx, end_idx, now),
            )

            # Automatic supersession of single-valued facts (event-time aware).
            if auto_supersede and cat in self._SINGLE_VALUED:
                self._auto_supersede(user_id, cat, atom_id, fact, now)

            # L3: Persona extraction with Conflict Auto-Resolution
            if cat in ("identity", "role", "employer", "preference", "budget", "location", "dislike"):
                self._update_persona_with_conflict_resolution(
                    user_id=user_id,
                    category=cat,
                    fact=fact,
                    confidence=weight,
                    source_atom_id=atom_id,
                    timestamp=now,
                )

        # Typed edges, written before the window index because supersession
        # from a contradictory edge must be visible to the same transaction.
        session_key = session_id or ""
        if dialogue_turns:
            for atom_id, turn_text in dialogue_turns:
                speaker = turn_text.split(":", 1)[0].strip().lower()
                if not speaker:
                    continue
                for predicate, obj in self._relation_edges(turn_text):
                    edge_id = f"E_{self._sha256(atom_id + predicate + obj)[:16]}"
                    self.conn.execute(
                        """INSERT OR REPLACE INTO l1_entity_edges
                           (id, user_id, session_id, atom_id, subject, predicate, object, ts)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (edge_id, user_id, session_key, atom_id, speaker, predicate, obj, now),
                    )
                    if auto_supersede:
                        self._supersede_conflicting_edge(
                            user_id, atom_id, speaker, predicate, obj, now
                        )

        # Turn-context index: store each dialogue turn next to its neighbours.
        # A follow-up turn often only carries meaning beside the turn before it
        # ("Caroline: yes, that too"), so recall scores the window and resolves
        # back to the exact turns. Windows never cross a session boundary.
        if dialogue_turns:
            self._window_terms.clear()
            session_key = session_id or ""
            rid = self._store.row_alias
            last = self.conn.execute(
                f"""SELECT {rid} AS row_id, seq, turn_text, window_text FROM l1_turn_windows
                   WHERE user_id = ? AND session_id = ?
                   ORDER BY seq DESC LIMIT 1""",
                (user_id, session_key),
            ).fetchone()
            seq = last["seq"] if last else 0
            for atom_id, turn_text in dialogue_turns:
                seq += 1
                if last is not None:
                    window_text = f"{last['turn_text']}\n{turn_text}"
                    # The previous turn now has a successor, so widen its window
                    # as well. This keeps the window symmetric for every turn.
                    self.conn.execute(
                        f"UPDATE l1_turn_windows SET window_text = ? WHERE {rid} = ?",
                        (f"{last['window_text']}\n{turn_text}", last["row_id"]),
                    )
                else:
                    window_text = turn_text
                self.conn.execute(
                    """INSERT OR REPLACE INTO l1_turn_windows
                       (atom_id, user_id, session_id, seq, turn_text, window_text, ts)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (atom_id, user_id, session_key, seq, turn_text, window_text, now),
                )
                last = {
                    "row_id": self.conn.execute(
                        f"SELECT {rid} AS row_id FROM l1_turn_windows WHERE atom_id = ?",
                        (atom_id,),
                    ).fetchone()["row_id"],
                    "seq": seq,
                    "turn_text": turn_text,
                    "window_text": window_text,
                }

        if extractor_turns:
            # Extracted facts share a session of their own: they are already
            # self-contained statements, so they should never be merged into a
            # neighbouring dialogue chunk.
            self._window_terms.clear()
            fact_session = f"{session_id or ''}::facts"
            row = self.conn.execute(
                """SELECT seq FROM l1_turn_windows
                   WHERE user_id = ? AND session_id = ?
                   ORDER BY seq DESC LIMIT 1""",
                (user_id, fact_session),
            ).fetchone()
            seq = row["seq"] if row else 0
            for atom_id, fact in extractor_turns:
                seq += 1
                self.conn.execute(
                    """INSERT OR REPLACE INTO l1_turn_windows
                       (atom_id, user_id, session_id, seq, turn_text, window_text, ts)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (atom_id, user_id, fact_session, seq, fact, fact, now),
                )

        # L2: Causal Episode Extraction (Causal & Temporal Links)
        # e.g., "X because Y", "X so Y", "due to X, Y"
        causal_matches = re.finditer(
            r"(.+?)\s+(?:because|since|as a result of|so that)\s+([^.,\n]+)",
            conversation,
            re.IGNORECASE,
        )
        for c_match in causal_matches:
            effect_part = c_match.group(1).strip()[-80:]
            cause_part = c_match.group(2).strip()[:80]
            if effect_part and cause_part:
                ep_id = f"L2_{self._sha256(log_id + cause_part + effect_part)[:16]}"
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO l2_episodes
                    (id, user_id, cause, effect, relation, source_id, ts)
                    VALUES (?, ?, ?, ?, 'causes', ?, ?)
                    """,
                    (ep_id, user_id, cause_part, effect_part, log_id, now),
                )

        # HLC stamps, inside the same transaction as the atoms they describe, so
        # a crash can never leave a stamped id with no atom or the reverse.
        if self.clock is not None:
            for atom_id, _fact, _cat, _weight, _start, _end in extracted_atoms:
                self.conn.execute(
                    """INSERT INTO l1_clocks (atom_id, user_id, writer, stamp)
                       VALUES (?, ?, ?, ?)""",
                    (atom_id, user_id, self.clock.node, self.clock.tick()),
                )
            self._clock_writes += 1
            if self._clock_writes % 64 == 0:
                self._persist_clock()

        return log_id

    def _run_extractor(self, extractor: Any, conversation: str) -> list[dict[str, Any]]:
        """Normalise whatever the caller's extractor returned into facts.

        Accepts a list of strings, a list of dicts, a single dict, or None.
        Errors raised by the extractor propagate: a silent fallback would make
        an extraction outage look like an empty conversation.
        """
        try:
            raw = extractor(conversation)
        except Exception as exc:
            raise RuntimeError(f"extractor failed: {exc}") from exc
        if raw is None:
            return []
        if isinstance(raw, (str, dict)):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            raise TypeError("extractor must return a string, dict, or list of them")
        facts: list[dict[str, Any]] = []
        for item in raw:
            if isinstance(item, str):
                item = {"fact": item}
            if not isinstance(item, dict):
                raise TypeError(
                    "extractor returned " + type(item).__name__ + ", expected str or dict"
                )
            text = str(item.get("fact", "")).strip()
            if not text:
                continue
            category = str(item.get("category") or "fact").strip().lower()
            if not re.fullmatch(r"[a-z_]{1,32}", category):
                raise ValueError("extractor category must be lowercase snake_case")
            importance = item.get("importance", 0.9)
            if isinstance(importance, bool) or not isinstance(importance, (int, float)):
                raise TypeError("extractor importance must be a number")
            if not 0.0 <= float(importance) <= 1.0:
                raise ValueError("extractor importance must be between 0 and 1")
            facts.append(
                {"fact": text[:2000], "category": category, "importance": float(importance)}
            )
        return facts

    def _update_persona_with_conflict_resolution(
        self,
        user_id: str,
        category: str,
        fact: str,
        confidence: float,
        source_atom_id: str,
        timestamp: float,
    ) -> None:
        """Resolve conflicts when user preferences change over time.

        If a conflicting preference exists (e.g., previously 'I like Python',
        now 'I prefer Rust'), newer fact with sufficient confidence overrides
        and records the resolved state.
        """
        cur = self.conn.execute(
            "SELECT value, confidence, updated_at FROM l3_persona WHERE user_id = ? AND key = ?",
            (user_id, category),
        )
        row = cur.fetchone()

        if row is None:
            # First time recording this persona facet
            self.conn.execute(
                """
                INSERT INTO l3_persona (user_id, key, value, confidence, source_atom_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, category, fact, confidence, source_atom_id, timestamp),
            )
        else:
            # Conflict auto-resolution: if newer or higher confidence, replace
            prev_updated = row["updated_at"]
            is_newer = timestamp >= prev_updated
            if is_newer:
                self.conn.execute(
                    """
                    UPDATE l3_persona
                    SET value = ?, confidence = ?, source_atom_id = ?, updated_at = ?
                    WHERE user_id = ? AND key = ?
                    """,
                    (fact, confidence, source_atom_id, timestamp, user_id, category),
                )

    # Deterministic typed-relation patterns. Only first-person predicates are
    # matched, so the subject is always known: the speaker of the turn. Fancier
    # parsing would need a model, and a wrong edge is worse than a missing one.
    _EDGE_PATTERNS: tuple[tuple[str, str], ...] = (
        ("works_at", r"(?i:\b(?:i work (?:at|for)|i am working (?:at|for)|i'm working (?:at|for)|i joined|i started working (?:at|for))\s+)([A-Za-z0-9][\w'&.\-]*(?:\s+[A-Za-z0-9][\w'&.\-]*){0,3})"),
        ("lives_in", r"(?i:\b(?:i live in|i am living in|i'm living in|i moved to|i have moved to|i've moved to|i relocated to|i am based in|i'm based in)\s+)([A-Za-z0-9][\w'&.\-]*(?:\s+[A-Za-z0-9][\w'&.\-]*){0,2})"),
        ("studied_at", r"(?i:\b(?:i studied at|i study at|i am studying at|i'm studying at|i went to|i graduated from)\s+)([A-Za-z0-9][\w'&.\-]*(?:\s+[A-Za-z0-9][\w'&.\-]*){0,3})"),
        ("likes", r"(?i:\b(?:i love|i like|i really like|i enjoy)\s+)([A-Za-z0-9][\w'&.\-]*(?:\s+[A-Za-z0-9][\w'&.\-]*){0,3})"),
        ("dislikes", r"(?i:\b(?:i hate|i dislike|i don't like|i do not like|i can't stand)\s+)([A-Za-z0-9][\w'&.\-]*(?:\s+[A-Za-z0-9][\w'&.\-]*){0,3})"),
    )
    _EDGE_OBJECT_TAIL = frozenset({
        "a", "an", "the", "and", "but", "so", "because", "with", "too", "also",
        "now", "again", "there", "here", "this", "that", "it", "them", "him", "her",
    })
    _EDGE_OPPOSITE = {"likes": "dislikes", "dislikes": "likes"}
    _EDGE_PREDICATE_HINTS = {
        "works_at": {"work", "works", "working", "job", "employer", "company", "employed", "employment", "role"},
        "lives_in": {"live", "lives", "living", "home", "city", "town", "address", "moved", "relocated", "based", "reside"},
        "studied_at": {"study", "studied", "school", "college", "university", "degree", "graduated", "class"},
        "likes": {"like", "likes", "love", "loves", "enjoy", "enjoys", "prefer", "favourite", "favorite", "hobby"},
        "dislikes": {"hate", "hates", "dislike", "dislikes", "avoid", "avoids", "allergic"},
    }

    def _relation_edges(self, text: str) -> list[tuple[str, str]]:
        """Return ``(predicate, object)`` pairs asserted in one utterance.

        Objects are trimmed of trailing connectives ("the gym because ..." ->
        "the gym") so an edge stores a thing, not half a sentence.
        """
        found: list[tuple[str, str]] = []
        for predicate, pattern in self._EDGE_PATTERNS:
            for match in re.finditer(pattern, text):
                words = match.group(1).split()
                while len(words) > 1 and words[-1].lower().strip(".,!?;:") in self._EDGE_OBJECT_TAIL:
                    words.pop()
                obj = " ".join(words).strip(" .,!?;:")
                if len(obj) < 2:
                    continue
                if (predicate, obj.lower()) not in [(p, o.lower()) for p, o in found]:
                    found.append((predicate, obj))
        return found

    def _record_supersession(
        self,
        user_id: str,
        old_atom_id: str,
        new_atom_id: str,
        ts: float,
        relation: str = "supersedes",
    ) -> None:
        if old_atom_id == new_atom_id:
            return
        self.conn.execute(
            "INSERT OR IGNORE INTO l1_atom_relations "
            "(old_atom_id, new_atom_id, user_id, relation, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (old_atom_id, new_atom_id, user_id, relation, ts),
        )
        if relation == "supersedes":
            # Close the interval at the moment the replacement became true. Only
            # the first supersession closes it: a fact that was replaced twice
            # still stopped being true the first time.
            self.conn.execute(
                "UPDATE l1_atoms SET valid_to = ? WHERE id = ? AND valid_to IS NULL",
                (ts, old_atom_id),
            )

    def _supersede_conflicting_edge(
        self,
        user_id: str,
        atom_id: str,
        subject: str,
        predicate: str,
        obj: str,
        ts: float,
    ) -> None:
        """Resolve a contradiction the atom layer cannot see.

        "I work at the clinic" and "I work at the hospital" are different atoms
        in different logs with no shared category, so nothing supersedes them.
        A typed edge makes the conflict explicit: same subject, same predicate,
        different object. Opposite polarity (like/dislike of the same object) is
        the same rule with the predicates swapped.
        """
        rows = self.conn.execute(
            "SELECT atom_id, predicate, object, ts FROM l1_entity_edges "
            "WHERE user_id = ? AND subject = ? AND atom_id <> ?",
            (user_id, subject, atom_id),
        ).fetchall()
        for row in rows:
            conflicts = (
                row["predicate"] == predicate
                and row["object"].lower() != obj.lower()
            ) or (
                self._EDGE_OPPOSITE.get(predicate) == row["predicate"]
                and row["object"].lower() == obj.lower()
            )
            if not conflicts:
                continue
            if row["ts"] <= ts:
                self._record_supersession(user_id, row["atom_id"], atom_id, ts)
            else:
                self._record_supersession(user_id, atom_id, row["atom_id"], row["ts"])

    # ------------------------------------------------------------------
    # Feedback substrate: what a caller knows and the engine cannot
    # ------------------------------------------------------------------
    def record_feedback(
        self,
        query: str,
        atom_id: str,
        user_id: str = "default",
        relevant: bool = True,
        ts: float | None = None,
    ) -> int:
        """Record whether a recalled atom actually answered the question.

        An agent knows something the engine does not: after it used (or ignored)
        a memory, the outcome is observable. Rows are append-only and never
        modify the atom, so a mistaken label is offset by later ones and the
        whole signal can be dropped without touching memory content.
        """
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must not be empty")
        if not isinstance(atom_id, str) or not atom_id.strip():
            raise ValueError("atom_id must not be empty")
        stems = " ".join(sorted({self._stem(t) for t in re.findall(r"\w+", query.lower()) if len(t) > 1}))
        return self._store.record_feedback_row(
            user_id,
            query,
            stems,
            atom_id,
            1.0 if relevant else -1.0,
            time.time() if ts is None else ts,
        )

    def feedback_summary(self, user_id: str | None = None) -> dict[str, Any]:
        """Counts for the feedback collected so far, so the signal is inspectable."""
        where, params = ("WHERE user_id = ?", (user_id,)) if user_id else ("", ())
        row = self.conn.execute(
            f"""SELECT count(*) AS events,
                       coalesce(sum(CASE WHEN label > 0 THEN 1 ELSE 0 END), 0) AS relevant,
                       coalesce(sum(CASE WHEN label < 0 THEN 1 ELSE 0 END), 0) AS irrelevant,
                       count(DISTINCT query_stem) AS queries
                FROM recall_feedback {where}""",
            params,
        ).fetchone()
        events = int(row["events"] or 0)
        relevant = int(row["relevant"] or 0)
        return {
            "events": events,
            "relevant": relevant,
            "irrelevant": int(row["irrelevant"] or 0),
            "queries": int(row["queries"] or 0),
            "precision": round(relevant / events, 4) if events else 0.0,
        }

    def learned_term_weights(
        self,
        user_id: str | None = None,
        min_support: int = 2,
        max_terms: int = 256,
    ) -> dict[str, float]:
        """Terms that correlate with memories the caller accepted.

        Deliberately simple and inspectable: each stemmed term scores its net
        votes across the atoms marked relevant (+1) or irrelevant (-0.5, so a
        rejection takes two acceptances to cancel), needs ``min_support`` net
        votes to count at all, is normalised to [0, 1] and capped to
        ``max_terms``. This is a lexical prior learned from outcomes, not a
        model: you can read the whole thing with one query.
        """
        where, params = ("WHERE f.user_id = ?", (user_id,)) if user_id else ("", ())
        rows = self.conn.execute(
            f"""SELECT f.label, a.fact FROM recall_feedback f
                JOIN l1_atoms a ON a.id = f.atom_id {where}""",
            params,
        ).fetchall()
        votes: dict[str, float] = {}
        for row in rows:
            weight = 1.0 if row["label"] > 0 else -0.5
            for term in {self._stem(t) for t in re.findall(r"\w+", row["fact"].lower()) if len(t) > 2}:
                votes[term] = votes.get(term, 0.0) + weight
        signal = {t: v for t, v in votes.items() if v >= min_support}
        if not signal:
            return {}
        top = sorted(signal.items(), key=lambda kv: (-kv[1], kv[0]))[:max_terms]
        ceiling = max(v for _, v in top)
        return {term: round(value / ceiling, 4) for term, value in top}

    def learned_atom_weights(
        self,
        user_id: str | None = None,
        min_support: float = 1.0,
    ) -> dict[str, float]:
        """Per-memory weights from net feedback, normalised to [0, 1].

        The counterpart to ``learned_term_weights``: a term prior cannot tell
        two memories apart when both contain the query's words, but a caller
        saying "this one answered it" can. Net votes are summed and a memory
        needs ``min_support`` of them before it is trusted.
        """
        where, params = ("WHERE user_id = ?", (user_id,)) if user_id else ("", ())
        rows = self.conn.execute(
            f"""SELECT atom_id, sum(label) AS net FROM recall_feedback {where}
                GROUP BY atom_id""",
            params,
        ).fetchall()
        signal = {r["atom_id"]: float(r["net"]) for r in rows
                  if r["net"] is not None and float(r["net"]) >= min_support}
        if not signal:
            return {}
        ceiling = max(abs(v) for v in signal.values()) or 1.0
        return {atom: round(value / ceiling, 4) for atom, value in signal.items()}

    def clear_feedback(self, user_id: str | None = None) -> int:
        """Drop recorded feedback, keeping every memory intact."""
        if user_id:
            cur = self.conn.execute("DELETE FROM recall_feedback WHERE user_id = ?", (user_id,))
        else:
            cur = self.conn.execute("DELETE FROM recall_feedback")
        self.conn.commit()
        return int(cur.rowcount or 0)

    _SINGLE_VALUED = frozenset({"location", "role", "employer", "identity", "budget"})

    # Question words that point at a fact category even when the stored fact shares no words
    # with the question ("where do I live" -> "I moved to Madrid").
    _CATEGORY_HINTS = {
        "location": {"live", "lives", "living", "lived", "reside", "resides", "located", "based", "city", "address", "moved", "relocated"},
        "employer": {"employer", "company", "employed", "work", "works", "working", "joined", "workplace"},
        "role": {"role", "job", "title", "position", "profession", "occupation", "work", "works"},
        "identity": {"name", "called"},
        "budget": {"budget", "spend"},
    }

    def _auto_supersede(self, user_id: str, category: str, atom_id: str, fact: str, ts: float) -> None:
        """Keep one current value per single-valued category, using event time.

        A newer fact supersedes older ones (relation time = the newer fact's event time, so
        recall(as_of=...) sees history correctly). An older fact arriving late is recorded as
        already superseded by the newer one that exists. Identical text is treated as a repeat.
        """
        rows = self.conn.execute(
            "SELECT id, fact, ts FROM l1_atoms WHERE user_id = ? AND category = ? AND id <> ?",
            (user_id, category, atom_id),
        ).fetchall()
        for r in rows:
            if r["fact"].strip().lower() == fact.strip().lower():
                continue
            if r["ts"] <= ts:
                old, new, when = r["id"], atom_id, ts
            else:
                old, new, when = atom_id, r["id"], r["ts"]
            self._record_supersession(user_id, old, new, when)

    def supersede_fact(
        self, old_atom_id: str, new_atom_id: str, user_id: str
    ) -> str:
        """Record supersession with validation and insertion in one write transaction."""
        if not all(isinstance(v, str) and v.strip() for v in
                   (old_atom_id, new_atom_id, user_id)):
            raise ValueError("atom ids and user_id must be non-empty strings")
        if old_atom_id == new_atom_id:
            raise ValueError("a fact cannot supersede itself")

        # Acquire the SQLite writer reservation before validation so another
        # connection cannot delete or reassign either fact between check and insert.
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            return self._supersede_fact_in_transaction(
                old_atom_id, new_atom_id, user_id
            )

    def _supersede_fact_in_transaction(
        self, old_atom_id: str, new_atom_id: str, user_id: str
    ) -> str:
        old = self.conn.execute(
            "SELECT user_id, valid_from, valid_to FROM l1_atoms WHERE id = ?",
            (old_atom_id,),
        ).fetchone()
        new = self.conn.execute(
            "SELECT user_id, valid_from, valid_to FROM l1_atoms WHERE id = ?",
            (new_atom_id,),
        ).fetchone()
        if old is None or new is None:
            raise ValueError("both facts must exist")
        if old["user_id"] != user_id or new["user_id"] != user_id:
            raise ValueError("both facts must belong to the supplied user_id")
        cycle = self.conn.execute(
            """
            WITH RECURSIVE descendants(atom_id) AS (
                SELECT new_atom_id FROM l1_atom_relations
                WHERE old_atom_id = ? AND relation = 'supersedes'
                UNION
                SELECT r.new_atom_id FROM l1_atom_relations r
                JOIN descendants d ON r.old_atom_id = d.atom_id
                WHERE r.relation = 'supersedes'
            )
            SELECT 1 FROM descendants WHERE atom_id = ? LIMIT 1
            """, (new_atom_id, old_atom_id)
        ).fetchone()
        if cycle:
            raise ValueError("supersession would create a cycle")
        # Interval guards, promoted from the alpha-v2 prototype: a supersession
        # closes an open interval once, and it cannot be backdated before either
        # fact was true, because that would rewrite history to say a fact was
        # already replaced at a time the replacement did not yet exist.
        if old["valid_to"] is not None:
            raise ValueError("the fact is already superseded")
        if self.conn.execute(
            "SELECT 1 FROM l1_atom_relations WHERE old_atom_id = ? AND new_atom_id = ?",
            (old_atom_id, new_atom_id),
        ).fetchone():
            raise ValueError("the fact is already superseded by that replacement")
        created_at = time.time()
        if created_at < float(old["valid_from"] or 0.0):
            raise ValueError("supersession cannot precede the superseded fact's validity")
        if created_at < float(new["valid_from"] or 0.0):
            raise ValueError("supersession cannot precede the replacement's validity")
        self.conn.execute(
            """INSERT INTO l1_atom_relations
               (old_atom_id, new_atom_id, user_id, relation, created_at)
               VALUES (?, ?, ?, 'supersedes', ?)""",
            (old_atom_id, new_atom_id, user_id, created_at),
        )
        self.conn.execute(
            "UPDATE l1_atoms SET valid_to = ? WHERE id = ? AND valid_to IS NULL",
            (created_at, old_atom_id),
        )
        return self._sha256(
            f"{user_id}:{old_atom_id}:{new_atom_id}:{created_at}"
        )[:24]

    def _recall_turn_windows(
        self,
        q_terms: list[str],
        n: int,
        user_id: str | None,
        as_of: float | None,
        now: float,
        expansion: float = 0.0,
        rerank: Any = None,
        rerank_top_k: int | None = None,
        query: str = "",
        session_id: str | None = None,
        entity_stems: list[set[str]] | None = None,
        dense: Any = None,
        assembly_depth: int | None = None,
        max_chunk_turns: int = _MAX_CHUNK_TURNS,
        recorded_before: float | None = None,
    ) -> list[dict[str, Any]]:
        """Recall dialogue turns by scoring each turn inside its neighbour window.

        Consecutive turns are merged into one chunk so the caller receives an
        uninterrupted piece of conversation (with speaker names and one event
        date) instead of overlapping fragments. The window index only contains
        dialogue turns; prose and tool-log memories are handled by
        ``_recall_atoms``.
        """
        match_query = " OR ".join(self._fts_match_terms(q_terms))
        # Candidate narrowing is backend-specific (FTS5 bm25 here, tsvector on
        # Postgres); every score below is computed by this same Python code.
        rows = self._store.lexical_windows(
            user_id, session_id, as_of, q_terms, match_query,
            self._store.candidate_limit,
        )
        if recorded_before is not None:
            rows = [
                row
                for row in rows
                if float(_row_field(row, "recorded_at", 0.0) or 0.0) <= recorded_before
            ]
        if not rows and dense is None:
            # With dense fusion a query that shares no term with the store is
            # still answerable, so the early exit only applies to lexical-only
            # recall.
            return []
        # Corpus statistics are computed *inside the scope*. A scoped query that
        # still divides by the global document count ranks as if the whole store
        # competed for the slot, which is exactly the contamination scoping is
        # meant to remove.
        stats_key = (user_id, session_id)
        warm_stats = self._window_stats_cache.get(stats_key)
        if warm_stats is None:
            warm_stats = self._store.window_corpus_stats(user_id, session_id)
            self._window_stats_cache[stats_key] = warm_stats
        total_docs, avg_tokens = warm_stats

        def document_frequency(term: str) -> int:
            key = (user_id, session_id, term)
            cached = self._window_df_cache.get(key)
            if cached is None:
                cached = self._store.window_document_frequency(term, user_id, session_id)
                self._window_df_cache[key] = cached
            return cached

        idf: dict[str, float] = {}
        for term in {self._stem(t) for t in q_terms}:
            df = document_frequency(term)
            idf[term] = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
        k1, b = 1.2, 0.75

        def doc_score(tokens: Counter, doc_len: int, weights: dict[str, float]) -> float:
            total = 0.0
            for term, weight in weights.items():
                # ``_stem`` strips "ed"/"ing" from the stored side ("moved" ->
                # "mov") but leaves a bare "move" alone, so a question using the
                # base verb would score zero against the past tense and the
                # candidate would be dropped. Try the e-final variant too.
                tf = tokens.get(term, 0)
                if tf == 0 and len(term) > 3 and term.endswith("e"):
                    tf = tokens.get(term[:-1], 0)
                if tf == 0:
                    continue
                total += weight * (tf * (k1 + 1.0)) / (
                    tf + k1 * (1.0 - b + b * doc_len / avg_tokens)
                )
            return total

        candidates: list[tuple[Any, Counter, int, float]] = []
        for row in rows:
            tokens = self._window_terms.get(row["window_rowid"])
            if tokens is None:
                tokens = Counter(
                    self._stem(t) for t in re.findall(r"\w+", row["window_text"].lower())
                )
                self._window_terms[row["window_rowid"]] = tokens
            if entity_stems and not all(
                any(stem in tokens for stem in group) for group in entity_stems
            ):
                continue
            doc_len = max(1, sum(tokens.values()))
            score = doc_score(tokens, doc_len, idf)
            if score == 0.0:
                continue
            candidates.append((row, tokens, doc_len, score))

        if expansion > 0.0 and candidates:
            # Light pseudo-relevance feedback: the best few passages often use
            # the vocabulary the question paraphrases ("job" vs "work"). Their
            # rare terms are added at a fraction of the original term weight,
            # so the question still dominates the ranking.
            candidates.sort(key=lambda item: -item[3])
            weights = dict(idf)
            extra: list[str] = []
            for row, tokens, _doc_len, _score in candidates[:3]:
                for term, tf in tokens.items():
                    if term in weights or tf < 1 or len(term) < 3:
                        continue
                    df = document_frequency(term)
                    if 0 < df <= max(2, total_docs * 0.2) and term not in extra:
                        extra.append(term)
                        weights[term] = expansion * math.log(
                            1.0 + (total_docs - df + 0.5) / (df + 0.5)
                        )
                if len(extra) >= 8:
                    break
            if extra:
                candidates = [
                    (row, tokens, doc_len, doc_score(tokens, doc_len, weights))
                    for row, tokens, doc_len, _score in candidates
                ]


        if dense is not None:
            # Dense + lexical fusion. Lexical scoring cannot reach a paraphrase
            # ("car" for "vehicle") at any weight, so the dense ranking supplies
            # candidates the query terms never produced. Fusion is reciprocal
            # rank fusion, which needs no score calibration between the two.
            embedder, model_name, dense_weight = dense
            dense_ranked = self._dense_ranking(
                query or " ".join(q_terms), embedder, model_name, user_id, session_id
            )
            known = {row["window_rowid"] for row, *_ in candidates}
            dense_rank = {}
            for rank, (rid, _score) in enumerate(dense_ranked):
                dense_rank.setdefault(rid, rank)
            missing = [rid for rid in dense_rank if rid not in known][:25]
            if missing:
                # One batched fetch, not one round trip per candidate.
                extra_rows = self._store.turn_windows_by_ids(
                    missing, user_id, session_id
                )
                for row in extra_rows:
                    tokens = self._window_terms.get(row["window_rowid"])
                    if tokens is None:
                        tokens = Counter(
                            self._stem(t) for t in re.findall(r"\w+", row["window_text"].lower())
                        )
                        self._window_terms[row["window_rowid"]] = tokens
                    if entity_stems and not all(
                        any(stem in tokens for stem in group) for group in entity_stems
                    ):
                        continue
                    candidates.append((row, tokens, max(1, sum(tokens.values())), 0.0))
            lexical_rank = {
                row["window_rowid"]: rank
                for rank, row in enumerate(
                    r for r, _t, _d, score in sorted(candidates, key=lambda item: -item[3])
                    if score > 0.0
                )
            }
            fused = []
            for row, tokens, doc_len, score in candidates:
                rid = row["window_rowid"]
                value = 0.0
                if rid in lexical_rank:
                    value += 1.0 / (60 + lexical_rank[rid])
                if rid in dense_rank:
                    value += dense_weight / (60 + dense_rank[rid])
                fused.append((row, tokens, doc_len, value))
            candidates = fused

        ranked: list[dict[str, Any]] = []
        for row, _tokens, _doc_len, raw in candidates:
            if raw == 0.0:
                continue
            # Turn windows are ranked by lexical relevance alone. Recency is
            # already expressed in the returned event dates, and a decay
            # multiplier here measurably demotes the older sessions that
            # long-horizon questions ask about. It is applied later as a
            # tie-break inside a relevance band instead (_recency_band_order).
            retention = 1.0
            ranked.append({
                "id": row["atom_id"],
                "category": row["category"],
                "source_id": row["source_id"],
                "score": round(raw, 4),
                "retention": round(retention, 3),
                "ts": row["ts"],
                "_raw": raw,
                "_session": row["session_id"],
                "_seq": row["seq"],
                "_turn": row["turn_text"],
            })
        ranked.sort(key=lambda item: (item["_raw"], item["ts"]), reverse=True)
        if len(ranked) > _RANKED_CANDIDATE_CAP:
            ranked = ranked[:_RANKED_CANDIDATE_CAP]

        # Merge adjacent turns into contiguous chunks. Ranking order decides
        # which chunk "owns" a turn, so a chunk may still grow after it is
        # created; chunks are emitted in the order of their best member.
        # Only the head of the ranking may extend a chunk, and no chunk exceeds
        # three turns (the union of two overlapping one-turn windows). Without
        # these caps a weak tail hit keeps appending unrelated turns and the
        # caller pays for context it will never use.
        chunks: list[dict[str, Any]] = []
        max_chunks = 3 * n if rerank is not None else n
        # How deep into the ranking chunk assembly may look. `n` bounds the number
        # of chunks returned, not how far a chunk may reach for its neighbours: a
        # chunk that owns one hop of a multi-hop question will absorb the adjacent
        # turn carrying the other hop, and that turn usually sits below position n.
        # Traversing only 3*n made a small n return a different set, not a shorter
        # one; `assembly_depth` decouples the two.
        depth = (max(3 * n, _ASSEMBLY_DEPTH) if assembly_depth is None
                 else max(3 * n, assembly_depth))
        for item in ranked[:depth]:
            for chunk in chunks:
                if chunk["_session"] != item["_session"]:
                    continue
                if chunk["_hi"] - chunk["_lo"] + 1 >= max_chunk_turns:
                    continue
                if item["_seq"] == chunk["_hi"] + 1:
                    chunk["_hi"] = item["_seq"]
                    chunk["_turns"].append(item["_turn"])
                    break
                if item["_seq"] == chunk["_lo"] - 1:
                    chunk["_lo"] = item["_seq"]
                    chunk["_turns"].insert(0, item["_turn"])
                    chunk["_ts"] = item["ts"]
                    break
            else:
                if len(chunks) >= max_chunks:
                    continue
                chunks.append({
                    "id": item["id"],
                    "category": item["category"],
                    "source_id": item["source_id"],
                    "score": item["score"],
                    "retention": item["retention"],
                    "ts": item["ts"],
                    "_raw": item["_raw"],
                    "_session": item["_session"],
                    "_lo": item["_seq"],
                    "_hi": item["_seq"],
                    "_turns": [item["_turn"]],
                })

        chunks.sort(key=lambda chunk: chunk["_raw"], reverse=True)
        if rerank is not None and len(chunks) > 1:
            # Optional cross-encoder pass over the assembled chunks. Lexical
            # scoring decides which chunks exist; the reranker decides which of
            # them are worth the caller's context window. ``rerank_top_k`` caps
            # how many chunks are cross-encoded: everything below the cap keeps
            # its lexical order and is only used to fill slots the reranked head
            # cannot fill. A cross-encoder costs one forward pass per passage,
            # so this is the knob that makes the pass affordable per query.
            head = chunks if rerank_top_k is None else chunks[:rerank_top_k]
            scores = list(rerank(query, ["\n".join(c["_turns"]) for c in head]))
            if len(scores) == len(head):
                for chunk, score in zip(head, scores):
                    chunk["_ce"] = float(score)
                order = sorted(range(len(head)), key=lambda i: -float(scores[i]))
                tail = chunks[len(head):] if rerank_top_k is not None else []
                chunks = ([head[i] for i in order] + tail)[:n]
        out = [
            {
                "id": chunk["id"],
                "fact": "\n".join(chunk["_turns"]),
                "category": chunk["category"],
                "source_id": chunk["source_id"],
                "score": chunk["score"],
                "retention": chunk["retention"],
                "ts": chunk["ts"],
                # Ranking keys, kept only until ``recall`` has ordered the
                # returned set; ``_raw`` is the lexical score and ``_ce`` the
                # cross-encoder logit when a reranker ran.
                "_raw": chunk["_raw"],
                **({"_ce": chunk["_ce"]} if "_ce" in chunk else {}),
            }
            for chunk in chunks
        ]
        return out

    def _recall_atoms(
        self,
        query: str,
        q_terms: list[str],
        n: int,
        user_id: str | None,
        as_of: float | None,
        now: float,
        session_id: str | None = None,
        entity_stems: list[set[str]] | None = None,
        learned: dict[str, float] | None = None,
        learned_atoms: dict[str, float] | None = None,
        recorded_before: float | None = None,
    ) -> list[dict[str, Any]]:
        """Atom-level BM25 recall, used for prose input and legacy stores.

        ``learned`` maps stemmed terms to a prior derived from caller feedback
        (see ``learned_term_weights``); a match adds a bounded bonus to the
        term score, so feedback reorders candidates but cannot rescue a fact
        that shares no content term with the query.
        """

        def in_scope(fact: str) -> bool:
            if not entity_stems:
                return True
            tokens = {self._stem(t) for t in re.findall(r"\w+", fact.lower())}
            return all(bool(group & tokens) for group in entity_stems)

        if not q_terms:
            return []
        # Atoms promoted by ``consolidate()`` decay more slowly. The set is empty
        # until a consolidation pass runs, so the default path is untouched.
        semantic_ids = self._semantic_atom_ids(user_id)
        # FTS5 narrows candidates before Python applies importance and time-decay.
        # Quote each token so user input cannot inject FTS operators.
        scored_results = []
        atom_ids_accessed = []
        if q_terms:
            match_query = " OR ".join(self._fts_match_terms(q_terms))
            rows = [
                row
                for row in self._store.lexical_atoms(
                    user_id, session_id, as_of, q_terms, match_query, 200
                )
                if in_scope(row["fact"])
            ]
            if recorded_before is not None:
                # Transaction time, applied to the narrowed candidates: a fact the
                # store had not learned yet cannot be remembered.
                rows = [
                    row
                    for row in rows
                    if float(_row_field(row, "recorded_at", 0.0) or 0.0) <= recorded_before
                ]

            # Category routing: add the user's current facts of any category the question points at.
            hinted = sorted(c for c, words in self._CATEGORY_HINTS.items() if words & set(q_terms))
            cat_hits: set[str] = set()
            if hinted:
                seen_ids = {r["id"] for r in rows}
                for r in self._store.category_candidates(
                    hinted, user_id, session_id, as_of, 50
                ):
                    if not in_scope(r["fact"]):
                        continue
                    cat_hits.add(r["id"])
                    if r["id"] not in seen_ids:
                        rows.append(r)

            total_atoms, avg_tokens = self._corpus_stats()
            idf: dict[str, float] = {}
            for term in set(q_terms):
                df = self._document_frequency(term)
                idf[term] = math.log(1.0 + (total_atoms - df + 0.5) / (df + 0.5))
            k1, b = 1.2, 0.3

            for row in rows:
                fact = row["fact"]
                fact_lower = fact.lower()
                tokens = Counter(re.findall(r"\w+", fact_lower))
                # Stemmed counts, so a query token and a stored inflection of the
                # same word score as the same term ("working" against "works").
                stems = Counter()
                for token, count in tokens.items():
                    stems[self._stem(token)] += count
                doc_len = max(1, sum(tokens.values()))

                # Real IDF-weighted BM25: terms that occur in almost every memory
                # (the speakers' own names in a two-person chat, say) carry almost
                # no weight, so content words decide the ranking.
                term_score = 0.0
                for term, term_idf in idf.items():
                    term_stem = self._stem(term)
                    tf = tokens.get(term, 0)
                    if tf == 0:
                        tf = stems.get(term_stem, 0)
                    if tf == 0:
                        # Prefix-shaped fallback on the stem, so "deploying" still
                        # reaches a stored "deployment" the stemmer did not cut.
                        tf = sum(
                            count for token, count in tokens.items()
                            if len(term_stem) > 3 and term_stem in token
                        )
                    if tf == 0:
                        continue
                    term_score += term_idf * (tf * (k1 + 1.0)) / (
                        tf + k1 * (1.0 - b + b * doc_len / avg_tokens)
                    )
                if learned_atoms:
                    atom_weight = learned_atoms.get(row["id"])
                    if atom_weight:
                        term_score += atom_weight
                if learned:
                    prior = sum(
                        weight for term, weight in learned.items()
                        if stems.get(term)
                    )
                    if prior:
                        # Bounded, so a well-liked word cannot outrank a fact
                        # that actually answers the question.
                        term_score += min(prior, 3.0)
                if term_score == 0.0 and row["id"] in cat_hits:
                    term_score = 1.0          # matched by category, not by words
                if query.lower() in fact_lower:
                    term_score += 1.5

                # L5 Ebbinghaus retention: recency nudges the ranking, but the 50%
                # floor keeps long-horizon facts retrievable instead of decaying
                # to zero after a few months.
                delta_days = (now - row["ts"]) / 86400.0
                stability_days = consolidation_stability_days(
                    row["importance"],
                    row["access_count"],
                    semantic=row["id"] in semantic_ids,
                )
                epistemic = str(_row_field(row, "epistemic", "asserted") or "asserted")
                if epistemic == "inferred":
                    # An inference nothing has confirmed decays faster than an
                    # assertion; a verified memory decays at the normal rate.
                    stability_days *= _INFERRED_STABILITY_FACTOR
                retention_decay = 0.5 + 0.5 * math.exp(-delta_days / max(stability_days, 1.0))
                total_score = (term_score + row["importance"] * 0.6) * retention_decay

                if term_score > 0 or row["id"] in cat_hits:
                    scored_results.append({
                        "id": row["id"],
                        "fact": fact,
                        "category": row["category"],
                        "semantic": row["id"] in semantic_ids,
                        "epistemic": epistemic,
                        "source_id": row["source_id"],
                        "score": round(total_score, 4),
                        "retention": round(retention_decay, 3),
                        "ts": row["ts"],
                        "_raw": total_score,
                    })


        # Sort descending by composite score
        # Unrounded score first, then newest event time, so ties never favour stale facts.
        scored_results.sort(key=lambda x: (x["_raw"], x["ts"]), reverse=True)
        # Collapse duplicate memory text (repeated greetings, the same fact stored
        # by several rules) so every returned slot carries new information.
        top_k = []
        seen_facts: set[str] = set()
        for item in scored_results:
            key = re.sub(r"\W+", " ", item["fact"].lower()).strip()
            if key in seen_facts:
                continue
            seen_facts.add(key)
            top_k.append(item)
            if len(top_k) == n:
                break
        for item in top_k:
            item.pop("_raw", None)
        return top_k

    @staticmethod
    def _budget_units(text: str, token_counter: Any = None) -> int:
        """Count one candidate in the budget's unit: real tokens or words."""
        if token_counter is not None:
            return max(1, int(token_counter(text)))
        return len(re.findall(r"\w+", text))

    def _pack_budget_fragments(
        self,
        items: list[dict[str, Any]],
        q_terms: list[str],
        budget_tokens: int,
        n: int,
        token_counter: Any = None,
    ) -> list[dict[str, Any]] | None:
        """Split merged turn chunks into turns and pack the best ones.

        A merged chunk can hold a dozen turns, so packing whole chunks spends
        most of a small budget on text the query did not ask for. Each turn
        becomes its own candidate, scored with the ranker's lexical idiom
        (stem overlap weighted by rarity inside the candidate set) plus a small
        parent-rank prior, then packed greedily.

        Returns ``None`` when every candidate is a single turn, which leaves
        the whole-item packer and its ordering untouched.
        """
        if not any("\n" in str(item.get("fact") or "") for item in items):
            return None
        q_stems = {self._stem(term) for term in q_terms if term}
        seen: set[str] = set()
        candidates: list[dict[str, Any]] = []
        for rank, item in enumerate(items):
            fact = str(item.get("fact") or "")
            for piece in (line.strip() for line in fact.split("\n")):
                key = piece.lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                candidates.append(
                    {
                        "rank": rank,
                        "item": item,
                        "text": piece,
                        "stems": {self._stem(w) for w in re.findall(r"\w+", key)},
                    }
                )
        if not candidates:
            return None
        total = len(candidates)
        df: dict[str, int] = {}
        for cand in candidates:
            for stem in cand["stems"]:
                df[stem] = df.get(stem, 0) + 1
        for cand in candidates:
            overlap = sum(
                math.log(1.0 + (total - df[stem] + 0.5) / (df[stem] + 0.5))
                for stem in q_stems & cand["stems"]
            )
            cand["score"] = overlap / math.sqrt(max(1, len(cand["stems"]))) + 0.05 / (
                1 + cand["rank"]
            )
        candidates.sort(key=lambda c: (-c["score"], c["rank"], c["text"]))
        packed: list[dict[str, Any]] = []
        used = 0
        for cand in candidates:
            cost = self._budget_units(cand["text"], token_counter)
            if packed and (used + cost > budget_tokens or len(packed) >= n):
                continue
            packed.append(cand)
            used += cost
            if used >= budget_tokens or len(packed) >= n:
                break
        return [
            dict(
                cand["item"],
                fact=cand["text"],
                score=round(float(cand["score"]), 6),
                # Say what these are: pieces of a retrieved chunk, not
                # independently ranked memories.
                fragment=True,
            )
            for cand in packed
        ]

    def _confidence_corpus(
        self, user_id: str | None
    ) -> tuple[dict[str, float], int] | None:
        """IDF weights over a bounded sample of the tenant's stored facts.

        Returns ``(idf, n_docs)`` or ``None`` when the caller did not scope by
        user; the confidence scorer then falls back to the retrieved candidates
        as its corpus. The single-entry cache is keyed on the atom count and the
        newest timestamp, so any write invalidates it.
        """
        if not user_id:
            return None
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, MAX(ts) AS newest FROM l1_atoms WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        n_atoms = int((row["n"] if row else 0) or 0)
        if n_atoms == 0:
            return None
        key = (user_id, n_atoms, float((row["newest"] if row else 0.0) or 0.0))
        cached = self._confidence_corpus_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        rows = self.conn.execute(
            "SELECT fact FROM l1_atoms WHERE user_id = ? "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            (user_id, _CONFIDENCE_CORPUS_LIMIT),
        ).fetchall()
        texts = [str(item["fact"] or "") for item in rows]
        stats = (compute_corpus_idf(texts), len(texts))
        self._confidence_corpus_cache = (key, stats)
        return stats

    def recall(
        self,
        query: str,
        n: int = 5,
        user_id: str | None = None,
        include_policies: bool = True,
        as_of: float | None = None,
        now: float | None = None,
        reinforce: bool = True,
        turn_windows: bool = True,
        budget_tokens: int | None = None,
        token_counter: Any = None,
        pack_fragments: bool = False,
        expansion: float = 0.15,
        rerank: Any = None,
        rerank_top_k: int | None = None,
        session_id: str | None = None,
        entities: list[str] | None = None,
        dense: Any = None,
        dense_model: str = "default",
        dense_weight: float = 1.0,
        learned_boost: float = 0.0,
        assembly_depth: int | None = None,
        max_chunk_turns: int = _MAX_CHUNK_TURNS,
        min_score: float | None = None,
        abstain_on_low_confidence: bool = False,
        rerank_calibration: tuple[float, float] = (-1.5, 2.0),
        budget_policy: bool = False,
        layout: str = "ranked",
        recorded_before: float | None = None,
        expand_relations: bool = False,
        agent_roles: list[str] | None = None,
        acl: Any = None,
    ) -> dict[str, Any]:
        """Hybrid memory recall combining BM25 keyword matching, causal links,

        importance weighting, and L5 Ebbinghaus time-decay scoring.

        Dialogue turns are scored together with the turn before and after them,
        then merged into contiguous chunks; ``turn_windows=False`` scores each
        stored atom on its own text instead (useful for ablation).

        ``expansion`` adds rare terms from the best few passages back into the
        query (light pseudo-relevance feedback), which recovers paraphrases such
        as "job" for "work". Default 0.15; set 0 to score the query alone.

        ``budget_tokens`` caps what is returned: the highest-ranked memories
        are packed until the budget is reached, and at least one memory is
        always returned. Merged turn chunks are split back into their turns
        before packing, so a small budget buys several independent chances at
        the evidence instead of a couple of large chunks; each turn is scored
        against the query with the ranker's own lexical idiom. The budget is
        counted in words by default; pass ``token_counter`` (any
        ``text -> int`` callable, e.g. a BPE tokenizer) to have it counted in
        the caller's real units. ``pack_fragments=True`` splits merged turn
        chunks into their turns before packing, so the same budget buys more,
        smaller slots; it is opt-in because it measured *worse* evidence recall
        than packing whole chunks (67.70% vs 70.45% at ~420 tokens), and only
        wins on the answer-overlap proxies. This lets a caller trade recall for
        prompt cost explicitly instead of guessing a value of ``n``.

        ``rerank`` is an optional callable ``rerank(query, passages) -> scores``
        (for example a cross-encoder) applied to the merged turn chunks. It is a
        plug-in so the engine keeps zero third-party dependencies; the same
        query with no reranker is the default and is measurably faster.

        ``rerank_top_k`` bounds that pass: only the first ``rerank_top_k``
        chunks in lexical order are cross-encoded, and the rest keep their
        lexical order behind the reranked head. A cross-encoder pays one forward
        pass per passage, so this is the difference between reranking 30
        candidates and reranking 8; the measured effect of each setting is in
        ``benchmarks/README.md``.

        ``min_score`` and ``abstain_on_low_confidence`` turn the calibrated
        confidence signal into a gate. With neither set (the default) nothing is
        filtered and every result is returned exactly as before; ``confidence``,
        ``abstain_recommended`` and ``confidence_threshold`` are simply added to
        the response. Passing ``min_score`` (or ``abstain_on_low_confidence=True``)
        drops candidates whose confidence is below the threshold, which is how a
        caller gets ``results: []`` back for a question the store cannot answer.
        ``rerank_calibration`` is the ``(shift, temperature)`` pair used to map
        cross-encoder logits onto [0, 1]; see ``infinitydb.core.confidence``.

        ``session_id`` and ``entities`` restrict the search space before ranking:
        only memories from that session, and only memories mentioning every
        given entity, are considered. Scoping by session or entity is how a
        store with many conversations stays as accurate as one conversation.
        Typed relation edges are written at ingest and exposed through
        ``relations()``; they are deliberately not used to re-rank or expand the
        query, because every measured attempt to do so harmed recall (see the
        teardown's experiment log).

        ``dense`` enables semantic fusion: pass ``(embedder, model_name, weight)``
        or call ``recall(..., dense=(embedder, "minilm", 1.0))`` after
        ``index_dense(embedder, "minilm")``. Lexical and dense rankings are fused
        with reciprocal rank fusion, so a paraphrase the query never mentions can
        still surface. Off by default; the core ships no model.
        ``budget_policy=True`` replaces the caller's fixed budget with a
        deterministic per-question envelope (``infinitydb.core.budget``): a
        phrase-classified query class picks factual 250 / preference 400 /
        temporal 500 / multi_session 800 / procedural 800 tokens. Pass it
        *instead of* ``budget_tokens``; the chosen class and budget come back in
        ``budget``.

        ``layout="zones"`` emits the same memories in the three-zone order that
        keeps a prompt-cache prefix stable (``infinitydb.core.layout``), adds
        ``context`` (the assembled string), ``zones`` and ``zone_prefix_hash``.
        The default ``"ranked"`` order is unchanged, and only ``"zones"``
        reorders results, so a caller who wants rank keeps it.

        Recall latency depends on the database size, hardware, and workload.
        """
        if not isinstance(query, str):
            raise TypeError("query must be a string")
        if not isinstance(n, int) or isinstance(n, bool):
            raise TypeError("n must be a positive integer")
        if n < 1:
            raise ValueError("n must be a positive integer")
        if user_id is not None and (not isinstance(user_id, str) or not user_id.strip()):
            raise ValueError("user_id cannot be empty")
        if not isinstance(turn_windows, bool):
            raise TypeError("turn_windows must be a boolean")
        if budget_tokens is not None and (
            isinstance(budget_tokens, bool)
            or not isinstance(budget_tokens, int)
            or budget_tokens < 1
        ):
            raise ValueError("budget_tokens must be a positive integer or None")
        if token_counter is not None and not callable(token_counter):
            raise TypeError("token_counter must be a callable or None")
        if not isinstance(pack_fragments, bool):
            raise TypeError("pack_fragments must be a boolean")
        if not isinstance(expansion, (int, float)) or isinstance(expansion, bool):
            raise TypeError("expansion must be a number between 0 and 1")
        if not 0.0 <= float(expansion) <= 1.0:
            raise ValueError("expansion must be between 0 and 1")
        if rerank is not None and not callable(rerank):
            raise TypeError("rerank must be a callable or None")
        if rerank_top_k is not None and (
            isinstance(rerank_top_k, bool)
            or not isinstance(rerank_top_k, int)
            or rerank_top_k < 1
        ):
            raise ValueError("rerank_top_k must be a positive integer or None")
        if min_score is not None and (
            isinstance(min_score, bool)
            or not isinstance(min_score, (int, float))
            or not math.isfinite(float(min_score))
            or not 0.0 <= float(min_score) <= 1.0
        ):
            raise ValueError("min_score must be a number between 0 and 1 or None")
        if not isinstance(abstain_on_low_confidence, bool):
            raise TypeError("abstain_on_low_confidence must be a boolean")
        if not (
            isinstance(rerank_calibration, (tuple, list))
            and len(rerank_calibration) == 2
            and all(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                for value in rerank_calibration
            )
            and math.isfinite(float(rerank_calibration[0]))
            and math.isfinite(float(rerank_calibration[1]))
            and float(rerank_calibration[1]) > 0.0
        ):
            raise ValueError(
                "rerank_calibration must be a (shift, temperature) pair with temperature > 0"
            )
        if not isinstance(budget_policy, bool):
            raise TypeError("budget_policy must be a boolean")
        if budget_policy and budget_tokens is not None:
            raise ValueError(
                "pass either budget_tokens or budget_policy=True, not both"
            )
        if layout not in ("ranked", "zones"):
            raise ValueError("layout must be 'ranked' or 'zones'")
        if recorded_before is not None and (
            isinstance(recorded_before, bool)
            or not isinstance(recorded_before, (int, float))
            or not math.isfinite(float(recorded_before))
        ):
            raise ValueError("recorded_before must be a finite Unix timestamp or None")
        if not isinstance(expand_relations, bool):
            raise TypeError("expand_relations must be a boolean")
        if acl is not None and not (hasattr(acl, "acl_read") and hasattr(acl, "acl_write")):
            raise TypeError("acl must provide acl_read() and acl_write()")
        if dense is not None:
            if not (isinstance(dense, (tuple, list)) and len(dense) == 3):
                raise TypeError("dense must be a (embedder, model, weight) tuple or None")
            if not callable(dense[0]):
                raise TypeError("dense embedder must be callable")
            if not isinstance(dense[1], str) or not dense[1].strip():
                raise ValueError("dense model must be a non-empty string")
            if not isinstance(dense[2], (int, float)) or isinstance(dense[2], bool):
                raise TypeError("dense weight must be a number")
            if not 0.0 <= float(dense[2]) <= 5.0:
                raise ValueError("dense weight must be between 0 and 5")
        if session_id is not None and (
            not isinstance(session_id, str) or not session_id.strip()
        ):
            raise ValueError("session_id must be a non-empty string or None")
        entity_stems: list[set[str]] | None = None
        if entities is not None:
            if isinstance(entities, str) or not isinstance(entities, (list, tuple)):
                raise TypeError("entities must be a list of strings or None")
            entity_stems = []
            for entity in entities:
                if not isinstance(entity, str) or not entity.strip():
                    raise ValueError("entities must be non-empty strings")
                stems = {self._stem(t) for t in re.findall(r"\w+", entity.lower())}
                if stems:
                    entity_stems.append(stems)

        if as_of is not None and (
            isinstance(as_of, bool) or not isinstance(as_of, (int, float))
            or not math.isfinite(as_of)
        ):
            raise ValueError("as_of must be a finite Unix timestamp")

        start_time = time.perf_counter()
        _STOP = {"a", "an", "the", "is", "are", "was", "were", "be", "been", "of", "to", "in", "on", "at", "for",
                 "and", "or", "does", "do", "did", "what", "which", "who", "whom", "where", "when", "how", "why",
                 "my", "me", "i", "it", "its", "this", "that", "with", "as", "by", "from", "one"}
        q_all = [t for t in re.findall(r"\w+", query.lower()) if len(t) > 1]
        q_terms = [t for t in q_all if t not in _STOP] or q_all
        # Prior learned from caller feedback (record_feedback). Opt-in: it is
        # derived from labels supplied by whoever calls recall, so it can never
        # be part of the default path or of a benchmark number.
        learned = None
        learned_atoms = None
        if learned_boost > 0 and user_id:
            learned = {term: weight * learned_boost
                       for term, weight in self.learned_term_weights(user_id=user_id).items()}
            learned_atoms = {atom: weight * learned_boost
                             for atom, weight in self.learned_atom_weights(user_id=user_id).items()}
        # Decay is measured against as_of when given, else an explicit ``now``, else wall-clock.
        now = as_of if as_of is not None else (now if now is not None else time.time())

        # Deterministic budget policy: classify the question, then let the
        # packer spend that class's envelope. Off by default so no existing
        # caller's token count moves.
        decision = None
        if budget_policy:
            decision = classify_query(query)
            budget_tokens = decision.budget_tokens

        # Dialogue turns are retrieved through their neighbour window (a
        # follow-up turn often only makes sense beside the turn before it);
        # prose and legacy facts fall back to atom-level scoring.
        top_k: list[dict[str, Any]] = []
        if q_terms and turn_windows:
            top_k = self._recall_turn_windows(
                q_terms,
                n,
                user_id,
                as_of,
                now,
                expansion=float(expansion),
                rerank=rerank,
                rerank_top_k=rerank_top_k,
                query=query,
                session_id=session_id,
                entity_stems=entity_stems,
                dense=tuple(dense) if dense is not None else None,
                assembly_depth=assembly_depth,
                max_chunk_turns=max_chunk_turns,
                recorded_before=recorded_before,
            )
        if not top_k:
            top_k = self._recall_atoms(
                query, q_terms, n, user_id, as_of, now, session_id, entity_stems,
                learned, learned_atoms, recorded_before=recorded_before,
            )
        elif len(top_k) < n:
            # Merged turn chunks can leave slots unused. Fill them with prose,
            # tool-log and extracted-fact memories that are not already inside
            # a returned chunk, so a mixed store never loses whole modalities.
            seen = "\n".join(item["fact"] for item in top_k).lower()
            for item in self._recall_atoms(
                query, q_terms, n, user_id, as_of, now, session_id, entity_stems,
                learned, learned_atoms, recorded_before=recorded_before,
            ):
                if item["fact"].lower() in seen:
                    continue
                top_k.append(item)
                if len(top_k) == n:
                    break

        # Optional one-hop expansion along typed edges. Additive and bounded, so
        # a caller that never asks for it sees exactly the previous ranking.
        if expand_relations and top_k:
            top_k = self._expand_relation_neighbours(top_k, user_id)

        # Role-based read filtering, applied before packing so a denied memory
        # cannot consume part of the budget.
        if acl is not None and agent_roles is not None:
            top_k = [
                item
                for item in top_k
                if acl.acl_read(agent_roles, str(item.get("category") or ""))
            ]

        # Calibrated [0, 1] confidence, and the optional abstention gate. This
        # runs before the token budget hands out slots because the gate asks
        # whether the store holds evidence at all, not whether it fits in this
        # call's budget. Filtering here therefore returns [] for a question the
        # store cannot answer instead of a context window of weak matches.
        shift, temperature = rerank_calibration
        top_k, confidence_meta = score_candidates_confidence(
            query=query,
            candidates=top_k,
            corpus_statistics=self._confidence_corpus(user_id),
            has_reranker=rerank is not None,
            rerank_shift=float(shift),
            rerank_temperature=float(temperature),
            min_score=min_score,
            abstain_on_low_confidence=abstain_on_low_confidence,
        )

        # Pack the highest-ranked memories into an explicit budget. Merged turn
        # chunks are split back into turns first, so a small budget buys several
        # independent chances at the evidence instead of two or three large
        # chunks (measured: 2.8 chunks at 433 tokens, 70.45% evidence recall).
        if budget_tokens is not None and top_k:
            fragments = (
                self._pack_budget_fragments(
                    top_k, q_terms, budget_tokens, n, token_counter
                )
                if pack_fragments
                else None
            )
            if fragments is not None:
                top_k = fragments
            else:
                packed: list[dict[str, Any]] = []
                used = 0
                for item in top_k:
                    item_tokens = self._budget_units(item["fact"], token_counter)
                    if packed and used + item_tokens > budget_tokens:
                        continue
                    packed.append(item)
                    used += item_tokens
                    if used >= budget_tokens:
                        break
                top_k = packed

        # Recency breaks ties only, and only over the set that is already being
        # returned. Ordering here rather than before the budget pass keeps the
        # returned set (and therefore retrieval recall) identical; it decides
        # which of two near-tied memories the reader sees first.
        if top_k and not _is_historical_query(query):
            top_k = _recency_band_order(top_k)
        for item in top_k:
            item.pop("_raw", None)
            item.pop("_ce", None)

        # Optional three-zone emission. This is a different objective from
        # ranking: the prefix has to stay byte-stable, so the order is by
        # (zone, category, event time, id) and the assembled text is returned
        # with a hash over the two stable zones.
        context = None
        if layout == "zones" and top_k:
            context = build_context(top_k)
            top_k = order_by_zone(top_k)

        # Reinforce only the memories actually returned to the caller.
        top_ids = [item["id"] for item in top_k]
        if top_ids and reinforce:
            id_placeholders = ",".join("?" for _ in top_ids)
            self.conn.execute(
                f"UPDATE l1_atoms SET access_count = access_count + 1 WHERE id IN ({id_placeholders})",
                top_ids,
            )
            self.conn.commit()

        # Check L2 Causal edges
        causal_insights = []
        for item in top_k:
            c_cur = self.conn.execute(
                "SELECT cause, effect, relation FROM l2_episodes WHERE source_id = ?",
                (item["source_id"],),
            )
            for c_row in c_cur.fetchall():
                causal_insights.append({
                    "cause": c_row["cause"],
                    "effect": c_row["effect"],
                    "relation": c_row["relation"],
                })

        # Check L4 Enterprise Policies if requested
        relevant_policies = []
        if include_policies:
            if user_id is None:
                p_cur = self.conn.execute(
                    "SELECT id, rule, domain, priority FROM l4_policies "
                    "WHERE tenant_id IS NULL ORDER BY priority DESC LIMIT 3"
                )
            else:
                p_cur = self.conn.execute(
                    "SELECT id, rule, domain, priority FROM l4_policies "
                    "WHERE tenant_id IS NULL OR tenant_id = ? "
                    "ORDER BY priority DESC LIMIT 3",
                    (user_id,),
                )
            for p_row in p_cur.fetchall():
                relevant_policies.append({
                    "id": p_row["id"],
                    "rule": p_row["rule"],
                    "domain": p_row["domain"],
                    "priority": p_row["priority"],
                })

        elapsed_ms = (time.perf_counter() - start_time) * 1000.0

        return {
            "results": top_k,
            "confidence": confidence_meta["confidence"],
            "abstain_recommended": confidence_meta["abstain_recommended"],
            "confidence_threshold": confidence_meta["confidence_threshold"],
            "causal_graph": causal_insights,
            "policies": relevant_policies,
            "budget": None
            if decision is None
            else {
                "query_class": decision.query_class,
                "budget_tokens": decision.budget_tokens,
                "matched": list(decision.matched),
            },
            "context": None if context is None else context["text"],
            "zones": None if context is None else context["zones"],
            "zone_prefix_hash": None if context is None else context["prefix_hash"],
            "latency_ms": round(elapsed_ms, 2),
            # Token savings depend on the caller's prompt construction and tokenizer;
            # the engine cannot truthfully report a universal percentage.
            "tokens_saved": None,
            "proof_available": True,
        }

    def audit_records(self, user_id: str = "default") -> list[dict[str, Any]]:
        """Every atom for one tenant with its proof row and source text.

        Backs `infinitydb.audit.export_bundle`. Ordered by event time then id so
        two exports of an unchanged store produce identical bundles.
        """
        cur = self.conn.execute(
            """
            SELECT a.id AS atom_id, a.fact, a.ts, p.hash, p.source_log_id,
                   p.raw_snippet, p.char_start, p.char_end, l.raw
            FROM l1_atoms a
            LEFT JOIN l6_proof p ON p.atom_id = a.id
            LEFT JOIN l0_logs l ON l.id = p.source_log_id
            WHERE a.user_id = ?
            ORDER BY a.ts ASC, a.id ASC
            """,
            (user_id,),
        )
        return [dict(row) for row in cur.fetchall()]

    def get_proof(self, atom_id: str) -> dict[str, Any] | None:
        """Retrieve provenance and cryptographically verify it against L0."""
        from infinitydb.core.proof import verify_proof

        cur = self.conn.execute(
            """
            SELECT p.atom_id, p.hash, p.source_log_id, p.raw_snippet,
                   p.char_start, p.char_end, p.ts, l.raw, a.fact
            FROM l6_proof p
            JOIN l0_logs l ON p.source_log_id = l.id
            JOIN l1_atoms a ON a.id = p.atom_id
            WHERE p.atom_id = ?
            """,
            (atom_id,),
        )
        row = cur.fetchone()
        if not row:
            return None

        verified = verify_proof(
            row["hash"],
            row["fact"],
            row["source_log_id"],
            row["raw"],
            row["char_start"],
            row["char_end"],
        )
        return {
            "atom_id": row["atom_id"],
            "hash": row["hash"],
            "source_log_id": row["source_log_id"],
            "raw_snippet": row["raw_snippet"],
            "char_range": [row["char_start"], row["char_end"]],
            "verified": verified,
            "timestamp": row["ts"],
        }

    # ------------------------------------------------------------------
    # Tier 2: typed edges, intervals and transaction time
    # ------------------------------------------------------------------
    def link_facts(
        self,
        source_atom_id: str,
        target_atom_id: str,
        relation: str = "caused_by",
        user_id: str = "default",
        at: float | None = None,
    ) -> str:
        """Record a typed, non-temporal edge between two facts.

        ``supersedes`` says one fact replaced another; these say *how* two facts
        relate when neither replaced the other: ``caused_by`` (this happened
        because of that), ``part_of`` (this is a component of that) and
        ``requires_skill`` (this task needs that procedure). The edge is stored
        beside the atoms and never modifies them, so both L6 proofs keep
        verifying.
        """
        valid = ("caused_by", "part_of", "requires_skill")
        if relation not in valid:
            raise ValueError(f"relation must be one of {valid}; use supersede_fact() for 'supersedes'")
        for name, value in (("source_atom_id", source_atom_id), ("target_atom_id", target_atom_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if source_atom_id == target_atom_id:
            raise ValueError("an atom cannot relate to itself")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        rows = self.conn.execute(
            "SELECT id, user_id FROM l1_atoms WHERE id IN (?, ?)",
            (source_atom_id, target_atom_id),
        ).fetchall()
        owners = {row["id"]: row["user_id"] for row in rows}
        if len(owners) != 2:
            raise ValueError("both facts must exist")
        if any(owner != user_id for owner in owners.values()):
            raise ValueError("both facts must belong to the supplied user_id")
        created_at = time.time() if at is None else float(at)
        self.conn.execute(
            """INSERT OR IGNORE INTO l1_atom_relations
               (old_atom_id, new_atom_id, user_id, relation, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (source_atom_id, target_atom_id, user_id, relation, created_at),
        )
        self.conn.commit()
        return self._sha256(
            f"{user_id}:{source_atom_id}:{relation}:{target_atom_id}:{created_at}"
        )[:24]

    def edges_of(
        self,
        atom_id: str,
        user_id: str | None = None,
        relation: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Every typed or temporal edge touching one atom, in either direction."""
        if not isinstance(atom_id, str) or not atom_id.strip():
            raise ValueError("atom_id must be a non-empty string")
        if relation is not None and relation not in (
            "supersedes", "caused_by", "part_of", "requires_skill"
        ):
            raise ValueError("unknown relation")
        sql = (
            "SELECT old_atom_id, new_atom_id, relation, created_at "
            "FROM l1_atom_relations WHERE (old_atom_id = ? OR new_atom_id = ?)"
        )
        params: list[Any] = [atom_id, atom_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        if relation is not None:
            sql += " AND relation = ?"
            params.append(relation)
        sql += f" ORDER BY created_at ASC LIMIT {int(limit)}"
        edges = []
        for row in self.conn.execute(sql, params).fetchall():
            outgoing = row["old_atom_id"] == atom_id
            edges.append(
                {
                    "relation": row["relation"],
                    "direction": "out" if outgoing else "in",
                    "atom_id": atom_id,
                    "other_id": row["new_atom_id"] if outgoing else row["old_atom_id"],
                    "created_at": row["created_at"],
                }
            )
        return edges

    def atom_interval(self, atom_id: str) -> dict[str, Any] | None:
        """Both clocks and the validity interval for one atom."""
        if not isinstance(atom_id, str) or not atom_id.strip():
            raise ValueError("atom_id must be a non-empty string")
        row = self.conn.execute(
            """SELECT id, fact, category, ts, valid_from, valid_to, recorded_at, epistemic
               FROM l1_atoms WHERE id = ?""",
            (atom_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "atom_id": row["id"],
            "fact": row["fact"],
            "category": row["category"],
            "event_time": row["ts"],
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "recorded_at": row["recorded_at"],
            "epistemic": row["epistemic"],
        }

    def _expand_relation_neighbours(
        self,
        items: list[dict[str, Any]],
        user_id: str | None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """One optional hop from the best few results, as extra candidates.

        Kept strictly additive and bounded: three seeds, at most four edges each,
        five additions in total, each scored just below the memory that reached
        it. Off by default, because the measured teardown attempts to feed graph
        terms into ranking all hurt recall.
        """
        seen = {str(item.get("id")) for item in items}
        added: list[dict[str, Any]] = []
        for seed in items[:3]:
            try:
                edges = self.edges_of(str(seed.get("id")), user_id=user_id, limit=4)
            except ValueError:
                continue
            for edge in edges:
                if edge["relation"] == "supersedes":
                    continue
                other = edge["other_id"]
                if other in seen:
                    continue
                row = self.conn.execute(
                    """SELECT a.id, a.fact, a.category, a.source_id, a.ts, a.importance,
                              a.access_count, a.epistemic
                       FROM l1_atoms a
                       WHERE a.id = ?
                         AND NOT EXISTS (SELECT 1 FROM l1_atom_relations r
                                         WHERE r.old_atom_id = a.id
                                           AND r.relation = 'supersedes')
                         AND NOT EXISTS (SELECT 1 FROM l1_consolidation c
                                         WHERE c.atom_id = a.id
                                           AND (c.canonical_id <> a.id OR c.archived = 1))""",
                    (other,),
                ).fetchone()
                if row is None:
                    continue
                score = round(float(seed.get("score") or 0.0) * 0.9, 4)
                added.append(
                    {
                        "id": row["id"],
                        "fact": row["fact"],
                        "category": row["category"],
                        "semantic": False,
                        "source_id": row["source_id"],
                        "score": score,
                        "retention": 1.0,
                        "ts": row["ts"],
                        "relation": edge["relation"],
                        "_raw": score,
                    }
                )
                seen.add(other)
                if len(added) >= limit:
                    return items + added
        return items + added

    # ------------------------------------------------------------------
    # Tier 3: procedural memory
    # ------------------------------------------------------------------
    def add_procedure(
        self,
        trigger_pattern: str,
        steps: list[str] | tuple[str, ...],
        user_id: str = "default",
        importance: float = 0.95,
        ts: float | None = None,
        recorded_at: float | None = None,
    ) -> str:
        """Store a replayable procedure as an atom with ordered steps.

        The procedure is an ordinary L1 atom (category ``procedure``) plus an
        ``l1_procedures`` row, so it inherits an L6 proof, supersession and
        decay. ``trigger_pattern`` is what the procedure answers; ``steps`` is an
        ordered list, not prose, so a cheap model can replay it. No model is
        called to build either.
        """
        if not isinstance(trigger_pattern, str) or not trigger_pattern.strip():
            raise ValueError("trigger_pattern must be a non-empty string")
        if isinstance(steps, str) or not isinstance(steps, (list, tuple)):
            raise TypeError("steps must be a list of strings")
        cleaned = [str(step).strip() for step in steps]
        if not 1 <= len(cleaned) <= 20:
            raise ValueError("steps must contain between 1 and 20 steps")
        if any(not step for step in cleaned):
            raise ValueError("steps must not contain empty entries")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")

        now = time.time() if ts is None else float(ts)
        recorded = time.time() if recorded_at is None else float(recorded_at)
        text = f"When {trigger_pattern.strip()}: " + " -> ".join(cleaned)
        self._seq += 1
        log_id = f"L0_{self._sha256(text + str(now) + str(self._seq))[:16]}"
        atom_id = f"L1_{self._sha256(log_id + text)[:16]}"
        with self.conn:
            self.conn.execute(
                "INSERT INTO l0_logs VALUES (?, ?, ?, ?, ?, ?)",
                (log_id, user_id, "procedure", text, "{}", now),
            )
            self.conn.execute(
                """INSERT OR REPLACE INTO l1_atoms
                   (id, user_id, fact, category, source_id, importance, access_count, ts,
                    valid_from, valid_to, recorded_at, epistemic)
                   VALUES (?, ?, ?, 'procedure', ?, ?, 0, ?, ?, NULL, ?, 'asserted')""",
                (atom_id, user_id, text, log_id, float(importance), now, now, recorded),
            )
            self.conn.execute(
                """INSERT OR REPLACE INTO l6_proof
                   (atom_id, hash, source_log_id, raw_snippet, char_start, char_end, ts)
                   VALUES (?, ?, ?, ?, 0, ?, ?)""",
                (atom_id, self._sha256(text + log_id), log_id, text, len(text), now),
            )
            self.conn.execute(
                """INSERT OR REPLACE INTO l1_procedures
                   (atom_id, user_id, trigger_pattern, steps_json, success_count,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, 0, ?, ?)""",
                (
                    atom_id,
                    user_id,
                    trigger_pattern.strip(),
                    json.dumps(cleaned),
                    now,
                    now,
                ),
            )
        self._semantic_cache = None
        self._window_stats_cache.clear()
        self._window_df_cache.clear()
        self._atom_stats_cache = None
        self._atom_df_cache.clear()
        return atom_id

    def procedures(
        self,
        trigger: str | None = None,
        user_id: str = "default",
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Active procedures, best-success first, optionally matching a trigger.

        Matching is token overlap on the trigger and the steps, not a model: a
        query about "deploying the worker" reaches a procedure whose trigger says
        "deploy worker". A procedure that was superseded or cold-archived is not
        returned, exactly like any other atom.
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a non-empty string")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")
        rows = self.conn.execute(
            """SELECT p.atom_id, p.trigger_pattern, p.steps_json, p.success_count,
                      p.created_at, p.updated_at, a.fact, a.ts, a.epistemic
               FROM l1_procedures p
               JOIN l1_atoms a ON a.id = p.atom_id
               WHERE p.user_id = ?
                 AND NOT EXISTS (SELECT 1 FROM l1_atom_relations r
                                 WHERE r.old_atom_id = a.id)
                 AND NOT EXISTS (SELECT 1 FROM l1_consolidation c
                                 WHERE c.atom_id = a.id
                                   AND (c.canonical_id <> a.id OR c.archived = 1))
               ORDER BY p.success_count DESC, p.created_at DESC""",
            (user_id,),
        ).fetchall()
        wanted: set[str] = set()
        if trigger is not None:
            if not isinstance(trigger, str) or not trigger.strip():
                raise ValueError("trigger must be a non-empty string or None")
            wanted = {
                self._stem(token)
                for token in re.findall(r"\w+", trigger.lower())
                if len(token) > 2
            }
        found = []
        for row in rows:
            steps = json.loads(row["steps_json"])
            if wanted:
                haystack = {
                    self._stem(token)
                    for token in re.findall(
                        r"\w+", f"{row['trigger_pattern']} {' '.join(steps)}".lower()
                    )
                    if len(token) > 2
                }
                if not (wanted & haystack):
                    continue
            found.append(
                {
                    "atom_id": row["atom_id"],
                    "trigger_pattern": row["trigger_pattern"],
                    "steps": steps,
                    "success_count": row["success_count"],
                    "epistemic": row["epistemic"],
                    "fact": row["fact"],
                    "ts": row["ts"],
                }
            )
            if len(found) >= limit:
                break
        return found

    # ------------------------------------------------------------------
    # Tier 4: epistemic state and outcome reinforcement
    # ------------------------------------------------------------------
    def reinforce(
        self,
        atom_id: str,
        success: bool,
        user_id: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Record how an atom's memory performed on a real task.

        This is deliberately not retrieval frequency. A memory that was returned
        and did not help is a liability, while one that solved the task is
        evidence; ``success=True`` promotes the atom to ``verified`` and bumps a
        procedure's success count, ``success=False`` demotes it to ``inferred``,
        which decays faster in ``recall``. Nothing here rewrites ``fact``,
        ``source_id`` or any ``l6_proof`` row, so ``get_proof()`` still verifies
        afterwards, and every call appends to ``l1_outcomes``.
        """
        if not isinstance(atom_id, str) or not atom_id.strip():
            raise ValueError("atom_id must be a non-empty string")
        if not isinstance(success, bool):
            raise TypeError("success must be a boolean")
        row = self.conn.execute(
            "SELECT id, user_id FROM l1_atoms WHERE id = ?", (atom_id,)
        ).fetchone()
        if row is None:
            raise ValueError("atom not found")
        if user_id is not None and row["user_id"] != user_id:
            raise ValueError("atom does not belong to the supplied user_id")
        moment = time.time() if ts is None else float(ts)
        epistemic = "verified" if success else "inferred"
        with self.conn:
            self.conn.execute(
                "UPDATE l1_atoms SET epistemic = ? WHERE id = ?", (epistemic, atom_id)
            )
            if success:
                self.conn.execute(
                    "UPDATE l1_procedures SET success_count = success_count + 1, "
                    "updated_at = ? WHERE atom_id = ?",
                    (moment, atom_id),
                )
            self.conn.execute(
                """INSERT INTO l1_outcomes
                   (atom_id, user_id, success, epistemic_after, ts)
                   VALUES (?, ?, ?, ?, ?)""",
                (atom_id, row["user_id"], int(success), epistemic, moment),
            )
        procedure = self.conn.execute(
            "SELECT success_count FROM l1_procedures WHERE atom_id = ?", (atom_id,)
        ).fetchone()
        return {
            "atom_id": atom_id,
            "success": success,
            "epistemic": epistemic,
            "success_count": int(procedure["success_count"]) if procedure else None,
        }

    # ------------------------------------------------------------------
    # Tier 3: deterministic consolidation, promotion and cold archival
    # ------------------------------------------------------------------
    def _semantic_atom_ids(self, user_id: str | None) -> set[str]:
        """Atom ids promoted to semantic stability in this scope."""
        if self._store.backend_name != "sqlite":
            # Consolidation is implemented on the SQLite engine path, so a
            # Postgres store has no promotion state to read and no table to ask.
            return set()
        cached = self._semantic_cache
        if cached is not None and cached[0] == user_id:
            return cached[1]
        sql = (
            "SELECT atom_id FROM l1_consolidation "
            "WHERE canonical_id = atom_id AND semantic = 1"
        )
        params: list[Any] = []
        if user_id:
            sql += " AND user_id = ?"
            params.append(user_id)
        ids = {row[0] for row in self.conn.execute(sql, params).fetchall()}
        self._semantic_cache = (user_id, ids)
        return ids

    def consolidate(
        self,
        user_id: str | None = None,
        *,
        min_evidence: int = DEFAULT_MIN_EVIDENCE,
        min_sessions: int = DEFAULT_MIN_SESSIONS,
        archive: bool = True,
        tau: float = DEFAULT_TAU,
        now: float | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """One deterministic consolidation pass over the active L1 atoms.

        Four things happen, in this order, with no model and no network call:

        1. **Dedupe and evidence counting.** Active atoms are grouped by
           normalised ``(user, subject, predicate, object)`` — or, when the
           atom has no typed edge, by ``(user, category, normalised fact)``.
           Each group keeps one canonical atom (the earliest evidence) and the
           rest are folded into it. The canonical atom's ``evidence_count``,
           ``session_count`` and ``[valid_from, valid_to]`` bounds are recorded
           in ``l1_consolidation``, and every contributing L0 pointer is kept in
           ``l1_consolidation_evidence``.

        2. **Semantic promotion.** A group with at least ``min_evidence``
           mentions across at least ``min_sessions`` distinct sessions is
           marked semantic, which multiplies its L5 stability by
           :data:`SEMANTIC_STABILITY_MULTIPLIER` in ``recall``. A group that
           touches a supersession edge is never promoted: a fact that was
           replaced has evidence of *change*, not of stability.

        3. **Cold archival.** A single-mention, unpromoted atom whose Ebbinghaus
           decay has fallen below ``tau`` is excluded from recall's candidate
           scans. The atom row, its window and its proof chain stay in place, so
           ``get_proof()`` still verifies and ``as_of`` history is intact —
           archival is a visibility decision, not a delete.

        4. **Rebuild.** The pass deletes and recomputes this scope's
           consolidation state, so it is idempotent: a second pass over
           unchanged atoms writes the same rows. A later pass with a *lower*
           ``tau`` un-archives what a higher ``tau`` archived — the caller's
           schedule decides whether archival is monotone.

        ``dry_run=True`` computes and returns the same statistics without
        writing anything.
        """
        started = time.perf_counter()
        if self._store.backend_name != "sqlite":
            raise NotImplementedError(
                "consolidate() is implemented on the SQLite engine path; the "
                "Postgres engine store does not carry consolidation tables yet"
            )
        for name, value in (("min_evidence", min_evidence), ("min_sessions", min_sessions)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if isinstance(tau, bool) or not isinstance(tau, (int, float)):
            raise TypeError("tau must be a number")
        if not math.isfinite(float(tau)) or not 0.0 <= float(tau) <= 1.0:
            raise ValueError("tau must be between 0 and 1")
        if not isinstance(archive, bool) or not isinstance(dry_run, bool):
            raise TypeError("archive and dry_run must be booleans")
        if user_id is not None and (not isinstance(user_id, str) or not user_id.strip()):
            raise ValueError("user_id must be a non-empty string or None")
        if now is not None and (
            isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now))
        ):
            raise ValueError("now must be a finite Unix timestamp or None")
        moment = float(now) if now is not None else time.time()

        atom_sql = """
            SELECT a.id, a.user_id, a.fact, a.category, a.importance,
                   a.access_count, a.ts, a.source_id, l.session_id
            FROM l1_atoms a
            LEFT JOIN l0_logs l ON l.id = a.source_id
            WHERE 1 = 1
              AND NOT EXISTS (
                  SELECT 1 FROM l1_atom_relations r
                  WHERE r.old_atom_id = a.id AND r.relation = 'supersedes'
              )
        """
        edge_sql = (
            "SELECT atom_id, subject, predicate, object FROM l1_entity_edges"
        )
        params: list[Any] = []
        if user_id is not None:
            atom_sql += " AND a.user_id = ?"
            edge_sql += " WHERE user_id = ?"
            params.append(user_id)
        atom_sql += " ORDER BY a.ts ASC, a.id ASC"
        edge_sql += " ORDER BY ts ASC, id ASC"
        atoms = self.conn.execute(atom_sql, params).fetchall()
        # First edge per atom wins; an atom can assert several relations, and the
        # earliest is the one that identifies what it was stored for.
        edges: dict[str, tuple[str, str, str]] = {}
        for row in self.conn.execute(edge_sql, params).fetchall():
            edges.setdefault(row["atom_id"], (row["subject"], row["predicate"], row["object"]))

        # Atoms that were ever superseded (either side of the edge) are evidence
        # of change, so they are neither merged nor promoted.
        superseded: set[str] = set()
        relation_sql = (
            "SELECT old_atom_id, new_atom_id FROM l1_atom_relations "
            "WHERE relation = 'supersedes'"
        )
        for row in self.conn.execute(relation_sql).fetchall():
            superseded.add(row["old_atom_id"])
            superseded.add(row["new_atom_id"])

        groups: dict[tuple[str, ...], list[Any]] = {}
        for row in atoms:
            edge = edges.get(row["id"])
            key = consolidation_key(
                user_id=row["user_id"],
                category=row["category"],
                fact=row["fact"],
                subject=edge[0] if edge else None,
                predicate=edge[1] if edge else None,
                object_val=edge[2] if edge else None,
            )
            groups.setdefault(key, []).append(row)

        canonical_rows: list[tuple[Any, ...]] = []
        folded_rows: list[tuple[Any, ...]] = []
        evidence_rows: list[tuple[Any, ...]] = []
        promoted = archived = merged = 0
        for key in sorted(groups):
            members = groups[key]
            canonical = members[0]  # atoms are ordered by (ts, id): earliest wins
            sessions = {
                str(row["session_id"]) for row in members if row["session_id"]
            }
            evidence_count = len(members)
            session_count = max(1, len(sessions))
            valid_from = min(float(row["ts"]) for row in members)
            valid_to = max(float(row["ts"]) for row in members)
            semantic = (
                evidence_count >= min_evidence
                and session_count >= min_sessions
                and not any(row["id"] in superseded for row in members)
            )
            decay = decay_value(
                moment - float(canonical["ts"]),
                consolidation_stability_days(
                    canonical["importance"],
                    canonical["access_count"],
                    semantic=semantic,
                ),
            )
            cold = archive and is_archival_candidate(
                evidence_count=evidence_count,
                semantic=semantic,
                decay=decay,
                tau=tau,
            )
            promoted += int(semantic)
            archived += int(cold)
            merged += evidence_count - 1
            canonical_rows.append(
                (
                    canonical["id"],
                    canonical["user_id"],
                    canonical["id"],
                    evidence_count,
                    session_count,
                    valid_from,
                    valid_to,
                    int(semantic),
                    int(cold),
                    moment,
                )
            )
            for member in members:
                evidence_rows.append(
                    (
                        canonical["id"],
                        member["id"],
                        member["source_id"],
                        float(member["ts"]),
                    )
                )
                if member["id"] == canonical["id"]:
                    continue
                folded_rows.append(
                    (
                        member["id"],
                        member["user_id"],
                        canonical["id"],
                        1,
                        1,
                        float(member["ts"]),
                        float(member["ts"]),
                        0,
                        0,
                        moment,
                    )
                )

        if not dry_run:
            with self.conn:
                if user_id is None:
                    self.conn.execute("DELETE FROM l1_consolidation")
                    self.conn.execute("DELETE FROM l1_consolidation_evidence")
                else:
                    self.conn.execute(
                        "DELETE FROM l1_consolidation WHERE user_id = ?", (user_id,)
                    )
                    self.conn.execute(
                        "DELETE FROM l1_consolidation_evidence WHERE source_atom_id IN "
                        "(SELECT id FROM l1_atoms WHERE user_id = ?)",
                        (user_id,),
                    )
                self.conn.executemany(
                    """INSERT INTO l1_consolidation
                       (atom_id, user_id, canonical_id, evidence_count, session_count,
                        valid_from, valid_to, semantic, archived, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    canonical_rows + folded_rows,
                )
                self.conn.executemany(
                    """INSERT INTO l1_consolidation_evidence
                       (atom_id, source_atom_id, source_log_id, ts)
                       VALUES (?, ?, ?, ?)""",
                    evidence_rows,
                )
            self._semantic_cache = None
            self._confidence_corpus_cache = None
            self._window_stats_cache.clear()
            self._window_df_cache.clear()
            self._atom_stats_cache = None
            self._atom_df_cache.clear()

        return {
            "user_id": user_id,
            "active_atoms": len(atoms),
            "groups": len(groups),
            "canonical_atoms": len(canonical_rows),
            "atoms_merged": merged,
            "promoted": promoted,
            "archived": archived,
            "evidence_pointers": len(evidence_rows),
            "tau": float(tau),
            "min_evidence": min_evidence,
            "min_sessions": min_sessions,
            "now": moment,
            "dry_run": dry_run,
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    def retain(
        self,
        rules: Any,
        *,
        user_id: str | None = None,
        dry_run: bool = True,
        now: float | None = None,
        sample_size: int = 10,
        expected_plan_hash: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate a retention policy against L1 atoms, and optionally apply it.

        ``rules`` is a list of :class:`infinitydb.core.policy.RetentionRule`
        objects or the decoded JSON they are parsed from. The default is
        ``dry_run=True``: the same plan is computed and nothing is written, so a
        policy can be reviewed before it deletes anything.

        Rules are evaluated in order and the first match decides one atom's
        fate: ``action="keep"`` protects it, ``action="purge"`` selects it.
        Atoms no rule matches are left alone. A purge removes the atom, its L6
        proof, its consolidation state and its entity edges, and deletes the L0
        log row only when no surviving atom still points at it; one line is
        appended to ``l5_retention_log`` per purged atom, carrying the rule name
        and the fact's SHA-256 rather than the fact.

        What this does **not** do: it is not crypto-shredding. It deletes rows,
        so a restore of an older file can bring them back. For the property that
        survives a restore, erase the subject through ``ErasureAttestor`` so the
        key is revoked and the ledger can reconcile.
        """
        started = time.perf_counter()
        if self._store.backend_name != "sqlite":
            raise NotImplementedError(
                "retain() is implemented on the SQLite engine path; the "
                "Postgres engine store does not carry the retention journal yet"
            )
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a boolean")
        if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size < 0:
            raise ValueError("sample_size must be a non-negative integer")
        if user_id is not None and (not isinstance(user_id, str) or not user_id.strip()):
            raise ValueError("user_id must be a non-empty string or None")
        if now is not None and (
            isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now))
        ):
            raise ValueError("now must be a finite Unix timestamp or None")
        if expected_plan_hash is not None and (
            not isinstance(expected_plan_hash, str) or len(expected_plan_hash) != 64
        ):
            raise ValueError("expected_plan_hash must be a 64-character hex digest or None")
        parsed = parse_rules(rules)
        moment = float(now) if now is not None else time.time()

        atom_sql = """
            SELECT id, user_id, fact, category, epistemic, importance, ts, access_count
            FROM l1_atoms
            WHERE 1 = 1
        """
        params: list[Any] = []
        if user_id is not None:
            atom_sql += " AND user_id = ?"
            params.append(user_id)
        atom_sql += " ORDER BY ts ASC, id ASC"
        atoms = self.conn.execute(atom_sql, params).fetchall()

        evidence: dict[str, int] = {}
        for row in self.conn.execute(
            "SELECT atom_id, evidence_count FROM l1_consolidation"
        ).fetchall():
            evidence[row["atom_id"]] = int(row["evidence_count"])

        superseded: set[str] = set()
        for row in self.conn.execute(
            "SELECT old_atom_id, new_atom_id FROM l1_atom_relations "
            "WHERE relation = 'supersedes'"
        ).fetchall():
            superseded.add(row["old_atom_id"])
            superseded.add(row["new_atom_id"])

        per_rule = {rule.name: 0 for rule in parsed}
        selections: list[tuple[Any, str]] = []
        protected = 0
        skipped: dict[str, int] = {}
        for atom in atoms:
            matched_rule: str | None = None
            for rule in parsed:
                view = {
                    "category": atom["category"],
                    "epistemic": atom["epistemic"],
                    "importance": atom["importance"],
                    "ts": atom["ts"],
                }
                if not rule.selects(
                    view, now=moment, evidence_count=evidence.get(atom["id"], 1)
                ):
                    continue
                if rule.action == "keep":
                    protected += 1
                else:
                    reason = rule.refusal(view, superseded=atom["id"] in superseded)
                    if reason:
                        skipped[reason] = skipped.get(reason, 0) + 1
                    else:
                        matched_rule = rule.name
                break
            if matched_rule is not None:
                per_rule[matched_rule] += 1
                selections.append((atom, matched_rule))

        policy_hash = policy_digest(parsed)
        plan = plan_digest(
            parsed, user_id, [(rule_name, atom["id"]) for atom, rule_name in selections]
        )
        if expected_plan_hash is not None and expected_plan_hash != plan:
            raise ValueError(
                f"approved plan {expected_plan_hash} does not match this plan {plan}; "
                "nothing was deleted — re-run the dry run and approve the new hash"
            )

        purged = 0
        journalled = 0
        if not dry_run and selections:
            affected_users = sorted({atom["user_id"] for atom, _ in selections})
            ids = [atom["id"] for atom, _ in selections]
            with self.conn:
                for start in range(0, len(ids), 400):
                    chunk = ids[start : start + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    self.conn.execute(
                        f"DELETE FROM l6_proof WHERE atom_id IN ({placeholders})", chunk
                    )
                    self.conn.execute(
                        f"DELETE FROM l1_atom_relations WHERE old_atom_id IN ({placeholders}) "
                        f"OR new_atom_id IN ({placeholders})",
                        chunk + chunk,
                    )
                    self.conn.execute(
                        f"DELETE FROM l1_entity_edges WHERE atom_id IN ({placeholders})", chunk
                    )
                    self.conn.execute(
                        f"DELETE FROM l1_consolidation_evidence "
                        f"WHERE source_atom_id IN ({placeholders}) OR atom_id IN ({placeholders})",
                        chunk + chunk,
                    )
                    self.conn.execute(
                        f"DELETE FROM l1_consolidation WHERE atom_id IN ({placeholders})", chunk
                    )
                    purged += self.conn.execute(
                        f"DELETE FROM l1_atoms WHERE id IN ({placeholders})", chunk
                    ).rowcount
                last = self.conn.execute(
                    "SELECT entry_hash FROM l5_retention_log ORDER BY id DESC LIMIT 1"
                ).fetchone()
                previous = (last["entry_hash"] if last else "") or ""
                chain: list[tuple[Any, ...]] = []
                for atom, rule_name in selections:
                    body = {
                        "rule": rule_name,
                        "atom_id": atom["id"],
                        "user_id": atom["user_id"],
                        "category": atom["category"],
                        "epistemic": atom["epistemic"],
                        "importance": float(atom["importance"]),
                        "atom_ts": float(atom["ts"]),
                        "fact_sha256": self._sha256(str(atom["fact"])),
                        "recorded_at": moment,
                        "plan_hash": plan,
                        "policy_digest": policy_hash,
                    }
                    entry_hash = chain_hash(previous, body)
                    chain.append(
                        (
                            rule_name,
                            atom["id"],
                            atom["user_id"],
                            atom["category"],
                            atom["epistemic"],
                            float(atom["importance"]),
                            float(atom["ts"]),
                            body["fact_sha256"],
                            moment,
                            plan,
                            policy_hash,
                            previous,
                            entry_hash,
                        )
                    )
                    previous = entry_hash
                self.conn.executemany(
                    """INSERT INTO l5_retention_log
                       (rule, atom_id, user_id, category, epistemic, importance,
                        atom_ts, fact_sha256, recorded_at, plan_hash,
                        policy_digest, prev_hash, entry_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    chain,
                )
                journalled = len(selections)
                # A log row is only removed when the purge took its last atom:
                # other atoms may still use it as provenance.
                for affected in affected_users:
                    self.conn.execute(
                        """DELETE FROM l0_logs
                           WHERE user_id = ?
                             AND id NOT IN (SELECT source_id FROM l1_atoms
                                            WHERE user_id = ?)""",
                        (affected, affected),
                    )
            self._semantic_cache = None
            self._confidence_corpus_cache = None
            self._window_stats_cache.clear()
            self._window_df_cache.clear()
            self._atom_stats_cache = None
            self._atom_df_cache.clear()
            self._window_terms.clear()

        return {
            "user_id": user_id,
            "now": moment,
            "dry_run": dry_run,
            "atoms_scanned": len(atoms),
            "selected": len(selections),
            "purged": purged,
            "journalled": journalled,
            "protected": protected,
            "skipped": skipped,
            "plan_hash": plan,
            "policy_digest": policy_hash,
            "rules": [
                {"name": rule.name, "action": rule.action, "selected": per_rule[rule.name]}
                for rule in parsed
            ],
            "sample": [
                {
                    "atom_id": atom["id"],
                    "user_id": atom["user_id"],
                    "category": atom["category"],
                    "epistemic": atom["epistemic"],
                    "rule": rule_name,
                }
                for atom, rule_name in selections[:sample_size]
            ],
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 2),
        }

    def retention_journal(self, user_id: str | None = None) -> list[dict[str, Any]]:
        """Rows written by ``retain()``: rule, atom id, fact hash, timestamp."""
        if self._store.backend_name != "sqlite":
            raise NotImplementedError(
                "retention_journal() is implemented on the SQLite engine path"
            )
        sql = (
            "SELECT id, rule, atom_id, user_id, category, epistemic, importance, "
            "atom_ts, fact_sha256, recorded_at, plan_hash, policy_digest, "
            "prev_hash, entry_hash FROM l5_retention_log"
        )
        params: list[Any] = []
        if user_id is not None:
            sql += " WHERE user_id = ?"
            params.append(user_id)
        sql += " ORDER BY id ASC"
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def verify_retention_journal(self, user_id: str | None = None) -> dict[str, Any]:
        """Re-walk the retention journal's hash chain and report the first break.

        The chain is checked over *every* row, not only the requested scope,
        because a chain is a property of the whole file: verifying one tenant's
        slice of a tampered chain would pass while the file is still wrong. The
        scope only narrows the counts that are reported back.

        A clean result means no journal line was edited, reordered, duplicated
        or removed since it was written. It does **not** mean the store still
        holds no copy of those facts — that needs the store itself, which is why
        the head hash is the thing to publish somewhere outside the backup.
        """
        if self._store.backend_name != "sqlite":
            raise NotImplementedError(
                "verify_retention_journal() is implemented on the SQLite engine path"
            )
        rows = self.conn.execute(
            "SELECT id, rule, atom_id, user_id, category, epistemic, importance, "
            "atom_ts, fact_sha256, recorded_at, plan_hash, policy_digest, "
            "prev_hash, entry_hash FROM l5_retention_log ORDER BY id ASC"
        ).fetchall()
        previous = ""
        verified = True
        broken_at: int | None = None
        reason = ""
        scoped = 0
        plans: set[str] = set()
        policies: set[str] = set()
        for row in rows:
            if row["prev_hash"] != previous:
                verified = False
                broken_at = int(row["id"])
                reason = (
                    f"entry {row['id']} does not follow the previous entry "
                    f"(expected prev {previous[:16] or 'genesis'}, found "
                    f"{row['prev_hash'][:16] or 'genesis'})"
                )
                break
            expected = chain_hash(previous, _retention_entry_payload(row))
            if row["entry_hash"] != expected:
                verified = False
                broken_at = int(row["id"])
                reason = f"entry {row['id']} was modified (hash mismatch)"
                break
            previous = row["entry_hash"]
            if user_id is None or row["user_id"] == user_id:
                scoped += 1
                plans.add(row["plan_hash"])
                policies.add(row["policy_digest"])
        return {
            "entries": len(rows),
            "scoped_entries": scoped,
            "verified": verified,
            "head": previous,
            "broken_at": broken_at,
            "reason": reason,
            "plans": sorted(plans),
            "policies": sorted(policies),
        }

    def consolidation_provenance(
        self, canonical_id: str, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """Merged evidence for one canonical atom, with each proof re-verified.

        Returning ``proof_verified`` per source atom is the point: consolidation
        must be able to widen an atom's evidence without weakening the claim
        that every contributing fact is still traceable to the raw log it came
        from.
        """
        if not isinstance(canonical_id, str) or not canonical_id.strip():
            raise ValueError("canonical_id must be a non-empty string")
        row = self.conn.execute(
            """SELECT atom_id, user_id, canonical_id, evidence_count, session_count,
                      valid_from, valid_to, semantic, archived, updated_at
               FROM l1_consolidation WHERE atom_id = ?""",
            (canonical_id,),
        ).fetchone()
        if row is None:
            return None
        if user_id is not None and row["user_id"] != user_id:
            raise ValueError("atom does not belong to the supplied user_id")
        evidence = []
        for item in self.conn.execute(
            """SELECT e.source_atom_id, e.source_log_id, e.ts, l.session_id
               FROM l1_consolidation_evidence e
               LEFT JOIN l0_logs l ON l.id = e.source_log_id
               WHERE e.atom_id = ?
               ORDER BY e.ts ASC, e.source_atom_id ASC""",
            (canonical_id,),
        ).fetchall():
            proof = self.get_proof(item["source_atom_id"])
            evidence.append(
                {
                    "source_atom_id": item["source_atom_id"],
                    "source_log_id": item["source_log_id"],
                    "session_id": item["session_id"],
                    "ts": item["ts"],
                    "proof_verified": bool(proof and proof["verified"]),
                }
            )
        return {
            "atom_id": row["atom_id"],
            "user_id": row["user_id"],
            "canonical_id": row["canonical_id"],
            "evidence_count": row["evidence_count"],
            "session_count": row["session_count"],
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "semantic": bool(row["semantic"]),
            "archived": bool(row["archived"]),
            "updated_at": row["updated_at"],
            "evidence": evidence,
            "all_proofs_verified": bool(evidence) and all(
                entry["proof_verified"] for entry in evidence
            ),
        }

    @staticmethod
    def _normalise(vector: list[float]) -> "array":
        return array("f", normalise_vector(vector))

    @staticmethod
    def _dot(query: "array", blob: bytes) -> float:
        vec = array("f")
        vec.frombytes(blob)
        total = 0.0
        for a, b in zip(query, vec):
            total += a * b
        return total

    def index_dense(
        self,
        embedder: Any,
        model: str = "default",
        batch_size: int = 64,
        limit: int | None = None,
    ) -> int:
        """Embed every turn window that has no vector yet for ``model``.

        ``embedder`` is any callable mapping a list of strings to a list of
        float vectors (fastembed, sentence-transformers, or an API client). The
        engine ships none: a dense index is opt-in, so the zero-dependency core
        stays zero-dependency.
        """
        if not callable(embedder):
            raise TypeError("embedder must be a callable")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        rid = self._store.row_alias
        rows = self.conn.execute(
            f"""SELECT w.{rid} AS rid, w.window_text AS text
               FROM l1_turn_windows w
               WHERE NOT EXISTS (
                   SELECT 1 FROM l2_vectors v
                   WHERE v.model = ? AND v.window_rowid = w.{rid}
               )
               ORDER BY w.{rid}""",
            (model,),
        ).fetchall()
        if limit is not None:
            rows = rows[:limit]
        written = 0
        for start in range(0, len(rows), batch_size):
            batch = rows[start : start + batch_size]
            try:
                vectors = list(embedder([row["text"] for row in batch]))
            except Exception as exc:
                raise RuntimeError(f"dense embedder failed: {exc}") from exc
            if len(vectors) != len(batch):
                raise RuntimeError("dense embedder returned the wrong number of vectors")
            for row, vector in zip(batch, vectors):
                values = [float(x) for x in vector]
                self.conn.execute(
                    "INSERT OR REPLACE INTO l2_vectors (model, window_rowid, dim, vec) "
                    "VALUES (?, ?, ?, ?)",
                    (model, row["rid"], len(values), self._normalise(values).tobytes()),
                )
                written += 1
            self.conn.commit()
        return written

    def _dense_ranking(
        self,
        query: str,
        embedder: Any,
        model: str,
        user_id: str | None,
        session_id: str | None,
        limit: int = 50,
    ) -> list[tuple[int, float]]:
        try:
            vector = list(embedder([query]))[0]
        except Exception as exc:
            raise RuntimeError(f"dense embedder failed: {exc}") from exc
        query_vec = self._normalise([float(x) for x in vector])
        clause, params = "", []
        if session_id is not None:
            clause += " AND w.session_id = ?"
            params.append(session_id)
        if user_id:
            clause += " AND w.user_id = ?"
            params.append(user_id)
        rows = self.conn.execute(
            "SELECT v.window_rowid AS rid, v.vec AS vec FROM l2_vectors v "
            f"JOIN l1_turn_windows w ON w.{self._store.row_alias} = v.window_rowid "
            "WHERE v.model = ?" + clause,
            [model, *params],
        ).fetchall()
        if not rows:
            raise RuntimeError(
                "dense index is empty for this scope: call index_dense() before recall(dense=...)"
            )
        scored = [(row["rid"], self._dot(query_vec, row["vec"])) for row in rows]
        scored.sort(key=lambda pair: -pair[1])
        return scored[:limit]

    def relations(
        self,
        entity: str,
        user_id: str = "default",
        hops: int = 1,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Typed relation paths out of ``entity``, as stored at ingest.

        ``hops=1`` returns the edges the entity is the subject of;
        ``hops=2`` also follows each object as a subject, which is the
        multi-hop shape ("Caroline -> works_at -> the gym -> located_in ->
        Bristol"). This is an explicit graph query, not a ranking hint: the
        measured attempt to feed these terms into recall is in the teardown's
        experiment log and was reverted.
        """
        if not isinstance(entity, str) or not entity.strip():
            raise ValueError("entity must be a non-empty string")
        if isinstance(hops, bool) or not isinstance(hops, int) or not 1 <= hops <= 3:
            raise ValueError("hops must be an integer between 1 and 3")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")
        key = entity.strip().lower()
        # Every edge of the tenant is loaded because a hop can arrive from an
        # entity the query never named: a shared object links the two.
        rows = self.conn.execute(
            "SELECT subject, predicate, object, atom_id, ts FROM l1_entity_edges "
            "WHERE user_id = ? ORDER BY ts",
            (user_id,),
        ).fetchall()
        paths: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        frontier = {key}
        for hop in range(1, hops + 1):
            nxt: set[str] = set()
            for row in rows:
                subject = row["subject"].lower()
                obj = row["object"].lower()
                if subject in frontier:
                    direction, other = "out", obj
                elif obj in frontier:
                    # A shared object *is* the link: Caroline works at the gym
                    # and Tom works at the gym relates Caroline to Tom.
                    direction, other = "in", subject
                else:
                    continue
                fingerprint = (row["subject"], row["predicate"], row["object"])
                if fingerprint not in seen:
                    seen.add(fingerprint)
                    paths.append({
                        "hop": hop,
                        "direction": direction,
                        "subject": row["subject"],
                        "predicate": row["predicate"],
                        "object": row["object"],
                        "atom_id": row["atom_id"],
                        "ts": row["ts"],
                    })
                nxt.add(other)
            frontier = nxt - {key}
            if not frontier or len(paths) >= limit:
                break
        return paths[:limit]

    def rebuild_edges(self, user_id: str | None = None) -> int:
        """Re-extract typed edges from the turn index (migration / repair).

        Databases written before the edge index existed have no edges. Edges are
        derived data, so they can be rebuilt from the immutable turns at any
        time; the atoms, proofs and event times they point at are untouched.
        Returns the number of edges written.
        """
        sql = "SELECT atom_id, user_id, session_id, turn_text, ts FROM l1_turn_windows"
        params: list[Any] = []
        if user_id is not None:
            sql += " WHERE user_id = ?"
            params.append(user_id)
        rows = self.conn.execute(sql, params).fetchall()
        written = 0
        for row in rows:
            speaker = row["turn_text"].split(":", 1)[0].strip().lower() if ":" in row["turn_text"] else ""
            if not speaker or speaker.startswith("user"):
                continue
            for predicate, obj in self._relation_edges(row["turn_text"]):
                edge_id = f"E_{self._sha256(row['atom_id'] + predicate + obj)[:16]}"
                self.conn.execute(
                    """INSERT OR REPLACE INTO l1_entity_edges
                       (id, user_id, session_id, atom_id, subject, predicate, object, ts)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (edge_id, row["user_id"], row["session_id"], row["atom_id"],
                     speaker, predicate, obj, row["ts"]),
                )
                written += 1
        self.conn.commit()
        return written

    def contradictions(self, user_id: str = "default", limit: int = 50) -> list[dict[str, Any]]:
        """List detected contradictions as superseded fact pairs, newest first.

        Every row is a real audit trail: which fact was replaced, by which fact,
        and when the replacement took effect. Nothing is deleted, so an
        ``as_of`` query still sees the history.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be a positive integer")
        rows = self.conn.execute(
            """
            SELECT r.old_atom_id, r.new_atom_id, r.created_at,
                   old.fact AS old_fact, new.fact AS new_fact,
                   old.category AS category
            FROM l1_atom_relations r
            JOIN l1_atoms old ON old.id = r.old_atom_id
            JOIN l1_atoms new ON new.id = r.new_atom_id
            WHERE r.user_id = ? AND r.relation = 'supersedes'
            ORDER BY r.created_at DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [
            {
                "old_atom_id": row["old_atom_id"],
                "new_atom_id": row["new_atom_id"],
                "old_fact": row["old_fact"],
                "new_fact": row["new_fact"],
                "category": row["category"],
                "resolved_at": row["created_at"],
            }
            for row in rows
        ]

    def get_persona(self, user_id: str = "default") -> dict[str, str]:
        """L3 Dynamic Persona: return current resolved user profile."""
        cur = self.conn.execute(
            "SELECT key, value FROM l3_persona WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,),
        )
        return {row["key"]: row["value"] for row in cur.fetchall()}

    def persona_summary(self, user_id: str = "default", max_facts: int = 8) -> str:
        """Compact one-paragraph profile built from the resolved persona.

        Long agent sessions spend thousands of tokens re-reading raw turns to
        answer "who is this user". This returns the distilled state instead.
        It is a *summary* of already-resolved facts, so it is cheap and
        auditable; whether it improves retrieval is a separate question and is
        not claimed here.
        """
        if not isinstance(max_facts, int) or isinstance(max_facts, bool) or max_facts < 1:
            raise ValueError("max_facts must be a positive integer")
        persona = self.get_persona(user_id)
        if not persona:
            return ""
        order = ["identity", "role", "employer", "location", "budget", "goal", "preference", "dislike"]
        keys = [k for k in order if k in persona] + [k for k in persona if k not in order]
        parts = [f"{key}: {persona[key]}" for key in keys[:max_facts]]
        return "Profile — " + "; ".join(parts)

    def add_policy(
        self,
        rule: str,
        domain: str = "general",
        priority: float = 1.0,
        tenant_id: str | None = None,
    ) -> str:
        """Register a global policy or one scoped to a single tenant.

        Global policies (tenant_id=None) remain visible to every tenant.
        Tenant-scoped policies are returned only to the matching tenant.
        """
        if not isinstance(rule, str) or not rule.strip():
            raise ValueError("rule cannot be empty")
        if not isinstance(domain, str) or not domain.strip():
            raise ValueError("domain cannot be empty")
        if not isinstance(priority, (int, float)) or isinstance(priority, bool):
            raise TypeError("priority must be a number")
        if not math.isfinite(float(priority)):
            raise ValueError("priority must be finite")
        if tenant_id is not None and (
            not isinstance(tenant_id, str) or not tenant_id.strip()
        ):
            raise ValueError("tenant_id cannot be empty")

        scope = tenant_id or "global"
        pid = f"L4_{self._sha256(rule + domain + scope)[:16]}"
        # Update mutable policy fields without deleting/recreating the row.
        # In particular, created_at records the policy's original registration time.
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO l4_policies
                (id, rule, domain, priority, created_at, tenant_id)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    rule = excluded.rule,
                    domain = excluded.domain,
                    priority = excluded.priority,
                    tenant_id = excluded.tenant_id
                """,
                (pid, rule.strip(), domain.strip(), float(priority), time.time(), tenant_id),
            )
        return pid

    def export_graph(self, user_id: str = "default", format: str = "mermaid") -> str:
        """Export episodic memory graph to Mermaid or text representation."""
        cur = self.conn.execute(
            "SELECT cause, effect, relation FROM l2_episodes WHERE user_id = ?",
            (user_id,),
        )
        rows = cur.fetchall()
        if not rows:
            return "graph TD\n  Empty[No causal memory recorded]"

        lines = ["graph TD"]
        for idx, row in enumerate(rows):
            c_safe = re.sub(r'["\n]', "", row["cause"])[:30]
            e_safe = re.sub(r'["\n]', "", row["effect"])[:30]
            lines.append(f'  C{idx}["{c_safe}"] -->|{row["relation"]}| E{idx}["{e_safe}"]')
        return "\n".join(lines)

    def _erasure_ledger_file(self) -> str | None:
        """Sidecar ledger for a file-backed SQLite store, or ``None``.

        It lives beside the database, not inside it: restoring an older copy of
        the database file does not remove the revocation.
        """
        if self._store.backend_name != "sqlite" or self._is_memory:
            return None
        return f"{os.fspath(self.db_path)}.erasures.jsonl"

    def _reconcile_erasures(self) -> int:
        """Apply every recorded revocation to this store again.

        Called on open, so a restored pre-delete file cannot resurrect a user.
        Returns the number of deleted rows. The ledger's own rollback limit is
        the same one ``ErasureLedger`` documents: roll the sidecar back too and
        only a published anchor catches it.
        """
        path = self._erasure_ledger_file()
        if path is None:
            return 0
        removed = 0
        for tenant_id, user_id in ErasureLedger(path).revoked():
            if tenant_id != self.tenant_id:
                continue
            removed += sum(self._delete_user_rows(user_id).values())
        return removed

    def delete_user(self, user_id: str) -> dict[str, int]:
        """Atomically erase one user, with a write-ahead revocation for restores."""
        path = self._erasure_ledger_file()
        if path is not None:
            # Durable before the rows are touched. A later restore of an older
            # database file replays this entry on open.
            ErasureLedger(path).append(
                tenant_id=self.tenant_id,
                user_id=user_id,
                key_fingerprint=None,
                reason="delete_user",
            )
        return self._delete_user_rows(user_id)

    def _delete_user_rows(self, user_id: str) -> dict[str, int]:
        """Delete the user's rows and derived state without appending a ledger entry."""
        with self.conn:
            # Derived and schedule tables keyed by the user, or by the atom/log
            # rows that are deleted below. Subqueries avoid SQLite's host
            # parameter limit for large fact histories.
            self.conn.execute(
                "DELETE FROM recall_feedback WHERE user_id = ?", (user_id,)
            )
            self.conn.execute(
                "DELETE FROM l1_outcomes WHERE user_id = ?", (user_id,)
            )
            self.conn.execute("DELETE FROM l1_clocks WHERE user_id = ?", (user_id,))
            self.conn.execute(
                "DELETE FROM l1_write_counts WHERE user_id = ?", (user_id,)
            )
            self.conn.execute(
                "DELETE FROM l1_procedures WHERE user_id = ?", (user_id,)
            )
            self.conn.execute(
                "DELETE FROM l1_entity_edges WHERE user_id = ?", (user_id,)
            )
            self.conn.execute(
                """DELETE FROM l2_vectors
                   WHERE window_rowid IN (
                       SELECT rowid FROM l1_turn_windows WHERE user_id = ?
                   )""",
                (user_id,),
            )
            self.conn.execute(
                """DELETE FROM l1_consolidation_evidence
                   WHERE atom_id IN (SELECT id FROM l1_atoms WHERE user_id = ?)
                      OR source_atom_id IN (SELECT id FROM l1_atoms WHERE user_id = ?)
                      OR source_log_id IN (SELECT id FROM l0_logs WHERE user_id = ?)""",
                (user_id, user_id, user_id),
            )
            self.conn.execute(
                """DELETE FROM l1_consolidation
                   WHERE user_id = ?
                      OR atom_id IN (SELECT id FROM l1_atoms WHERE user_id = ?)
                      OR canonical_id IN (SELECT id FROM l1_atoms WHERE user_id = ?)""",
                (user_id, user_id, user_id),
            )
            # A subquery keeps proof deletion independent of SQLite's host-parameter
            # limit, even for tenants with very large fact histories.
            self.conn.execute(
                """DELETE FROM l6_proof
                   WHERE atom_id IN (
                       SELECT id FROM l1_atoms WHERE user_id = ?
                   )""",
                (user_id,),
            )
            self.conn.execute(
                "DELETE FROM l1_atom_relations WHERE user_id = ?", (user_id,)
            )
            c5 = self.conn.execute(
                "DELETE FROM l1_turn_windows WHERE user_id = ?", (user_id,)
            ).rowcount
            c1 = self.conn.execute(
                "DELETE FROM l1_atoms WHERE user_id = ?", (user_id,)
            ).rowcount
            c0 = self.conn.execute(
                "DELETE FROM l0_logs WHERE user_id = ?", (user_id,)
            ).rowcount
            c2 = self.conn.execute(
                "DELETE FROM l2_episodes WHERE user_id = ?", (user_id,)
            ).rowcount
            c3 = self.conn.execute(
                "DELETE FROM l3_persona WHERE user_id = ?", (user_id,)
            ).rowcount
            c4 = self.conn.execute(
                "DELETE FROM l4_policies WHERE tenant_id = ?", (user_id,)
            ).rowcount

        self._window_terms.clear()
        self._window_stats_cache.clear()
        self._window_df_cache.clear()
        self._atom_stats_cache = None
        self._atom_df_cache.clear()
        self._semantic_cache = None
        self._confidence_corpus_cache = None
        if self._store.backend_name == "sqlite" and not self._is_memory:
            # Drop WAL frames that still hold pre-delete page images.
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        return {
            "l0_logs_deleted": c0,
            "l1_turn_windows_deleted": c5,
            "l1_atoms_deleted": c1,
            "l2_episodes_deleted": c2,
            "l3_persona_deleted": c3,
            "l4_tenant_policies_deleted": c4,
        }

    def _persist_clock(self) -> None:
        """Save the clock's last stamp so a restart cannot reissue it."""
        if self.clock is None or self._store.backend_name != "sqlite":
            return
        self.conn.execute(
            "INSERT INTO infinitydb_schema_meta(key, value) VALUES ('hlc_state', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(self.clock.to_dict()),),
        )

    def timeline(self, user_id: str, *, limit: int | None = None) -> list[dict[str, Any]]:
        """This user's atoms in hybrid logical clock order, one row per atom.

        Empty when the engine was opened without a ``writer_id``: the stamps do
        not exist rather than being reconstructed from wall time, because a
        guessed order is not evidence of anything.
        """
        sql = (
            "SELECT c.atom_id, c.stamp, c.writer, a.fact, a.ts, a.recorded_at "
            "FROM l1_clocks c JOIN l1_atoms a ON a.id = c.atom_id "
            "WHERE c.user_id = ? ORDER BY c.stamp ASC"
        )
        params: list[Any] = [user_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(row) for row in self.conn.execute(sql, params)]

    def verify_total_order(self, user_id: str | None = None) -> dict[str, Any]:
        """Prove the stamps form one strict total order, or say where they do not.

        Checks: every stamp parses, no stamp repeats, the stamps sort the same
        way in Python and in SQLite, and every stamp has a live atom. Returns a
        report rather than raising, because this is meant to run in a release
        check and print what failed.
        """
        from infinitydb.hlc import StampError, total_order

        where, params = ("WHERE user_id = ?", (user_id,)) if user_id else ("", ())
        rows = self.conn.execute(
            f"SELECT c.atom_id, c.user_id, c.stamp FROM l1_clocks c {where}", params
        ).fetchall()
        report: dict[str, Any] = {
            "stamps": len(rows),
            "writers": [],
            "problems": [],
            "ok": True,
        }
        by_user: dict[str, list[str]] = {}
        writers = set()
        for row in rows:
            by_user.setdefault(row["user_id"], []).append(row["stamp"])
            writers.add(row["stamp"].rsplit("-", 1)[-1])
        report["writers"] = sorted(writers)
        for scope, stamps in by_user.items():
            try:
                ordered = total_order(stamps)
            except StampError as exc:
                report["ok"] = False
                report["problems"].append(f"{scope}: {exc}")
                continue
            sqlite_order = [
                row["stamp"]
                for row in self.conn.execute(
                    "SELECT stamp FROM l1_clocks WHERE user_id = ? ORDER BY stamp ASC",
                    (scope,),
                )
            ]
            if ordered != sqlite_order:
                report["ok"] = False
                report["problems"].append(
                    f"{scope}: Python and SQLite disagree on stamp order"
                )
        orphans = self.conn.execute(
            "SELECT count(*) FROM l1_clocks c "
            "WHERE NOT EXISTS (SELECT 1 FROM l1_atoms a WHERE a.id = c.atom_id)"
        ).fetchone()[0]
        if orphans:
            report["ok"] = False
            report["problems"].append(f"{orphans} stamp(s) without an atom")
        return report

    def close(self) -> None:
        """Close the connection and release its file, WAL or pool handles."""
        if self.clock is not None and self._store.backend_name == "sqlite":
            try:
                self._persist_clock()
                self.conn.commit()
            except Exception:  # pragma: no cover - closing must not raise
                pass
        self._store.close()

    def __enter__(self) -> "InfinityDB":
        """Allow deterministic connection cleanup with a context manager."""
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()

    def stats(self) -> dict[str, Any]:
        """Return system-wide statistics for L0-L6 memory layers."""
        l0_count = self.conn.execute("SELECT count(*) FROM l0_logs").fetchone()[0]
        l1_count = self.conn.execute("SELECT count(*) FROM l1_atoms").fetchone()[0]
        l2_count = self.conn.execute("SELECT count(*) FROM l2_episodes").fetchone()[0]
        l3_count = self.conn.execute("SELECT count(*) FROM l3_persona").fetchone()[0]
        l4_count = self.conn.execute("SELECT count(*) FROM l4_policies").fetchone()[0]
        l6_count = self.conn.execute("SELECT count(*) FROM l6_proof").fetchone()[0]
        windows_count = self.conn.execute(
            "SELECT count(*) FROM l1_turn_windows"
        ).fetchone()[0]
        # Consolidation is a SQLite-path feature; a Postgres store has no such
        # tables, and reporting zeros is more honest than raising from stats().
        if self._store.backend_name == "sqlite":
            l1_consolidated = self.conn.execute(
                "SELECT count(*) FROM l1_consolidation WHERE canonical_id <> atom_id"
            ).fetchone()[0]
            l1_promoted = self.conn.execute(
                "SELECT count(*) FROM l1_consolidation WHERE semantic = 1"
            ).fetchone()[0]
            l1_archived = self.conn.execute(
                "SELECT count(*) FROM l1_consolidation WHERE archived = 1"
            ).fetchone()[0]
        else:
            l1_consolidated = l1_promoted = l1_archived = 0
        return {
            "l0_raw_logs": l0_count,
            "l1_atom_facts": l1_count,
            "l1_turn_windows": windows_count,
            "l1_consolidated_duplicates": l1_consolidated,
            "l1_promoted_semantic": l1_promoted,
            "l1_archived_cold": l1_archived,
            "l2_causal_episodes": l2_count,
            "l3_personas": l3_count,
            "l4_policies": l4_count,
            "l6_cryptographic_proofs": l6_count,
            "backend": "SQLite-WAL" if self._store.backend_name == "sqlite" else "PostgreSQL",
            "tenant_id": self.tenant_id,
            "format_version": format_contract.FORMAT_VERSION,
            "writer_id": self.writer_id,
            # This is a design target, not a measured latency guarantee.
            "p95_recall_target_ms": "<5.0",
        }

# L0 WAL optimization

# L1 deterministic parser <10ms

# L1 importance 0.0-1.0

# L2 causal links

# hybrid scorer v1

# index on fact, ts

# concurrency fix

# GDPR delete

# L6 api

# user_id fix
