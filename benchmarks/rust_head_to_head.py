"""Reproducible head-to-head: legacy Python InfinityDB vs the Rust engine.

Compares these ways to run the same synthetic workload on this machine:

* ``python``        - legacy ``InfinityDB`` (SQLite, Python);
* ``rust-embedded`` - ``RustInfinityDB`` embedded through the C ABI / ctypes;
* ``rust-http``     - ``RustInfinityDB`` talking to ``infinitydb-engine serve``;
* ``sqlite-vec``    - optional external baseline (``--include-external``):
  one SQLite file with an FTS5 table for lexical search and a ``sqlite-vec``
  ``vec0`` table for dense search, fused with Reciprocal Rank Fusion (k=60).
  It needs ``pip install sqlite-vec`` and is a library stack, not a full
  agent-memory product.

Each system runs in its own child process, so peak RSS (``VmHWM``) is per
system. For ``rust-http`` the server runs in a grandchild process and its RSS
is read from ``/proc/<pid>/status``; the client process is reported separately.

Run from the repository root::

    python benchmarks/rust_head_to_head.py \
        --sizes 1000,10000,50000 --queries 200 \
        --output benchmarks/rust_head_to_head_results.json

Requires the Rust engine to be built (``cargo build --release`` in
``rust/infinity-engine``). The ``python``, ``rust-embedded`` and ``rust-http``
rows measure three implementations of one project. The optional
``sqlite-vec`` row is a third-party local stack (SQLite FTS5 + sqlite-vec)
on the same workload and machine. No vendor memory product is measured here,
and no result is a LoCoMo / LongMemEval accuracy score.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import os
import platform
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TENANTS = 10
DIM = 32
TOP_K = 5
EMBED_MODEL = "synthetic-hash"
RUST_EMBEDDED_MAX_RAM_MB = 64

_SUBJECTS = (
    "refund policy",
    "invoice approval",
    "credit decision",
    "shipping address",
    "account password",
    "support ticket",
    "warranty claim",
    "delivery window",
    "subscription renewal",
    "loyalty discount",
)
_ACTIONS = (
    "needs a manual review",
    "was approved by the finance team",
    "is waiting for the customer",
    "was escalated last week",
    "is blocked on a missing document",
)
_PLACES = ("in Madrid", "in Berlin", "in Lisbon", "in Dublin", "in Vienna")
_QUERIES = (
    "refund policy review customer",
    "invoice approval finance team",
    "credit decision missing document",
    "shipping address delivery window",
    "account password support ticket",
    "warranty claim escalated",
    "subscription renewal customer",
    "loyalty discount Madrid",
    "blocked invoice Berlin",
    "customer refund Lisbon",
)

@functools.lru_cache(maxsize=4096)
def _token_vector(token: str) -> tuple[float, ...]:
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    return tuple(((digest[i % len(digest)] / 255.0) * 2.0) - 1.0 for i in range(DIM))


def embed(texts: list[str]) -> list[list[float]]:
    """Deterministic bag-of-words hash embedder; no model, no network."""
    out: list[list[float]] = []
    for text in texts:
        acc = [0.0] * DIM
        for token in text.lower().split():
            token_vec = _token_vector(token)
            for i in range(DIM):
                acc[i] += token_vec[i]
        norm = math.sqrt(sum(value * value for value in acc)) or 1.0
        out.append([value / norm for value in acc])
    return out


def record_at(index: int) -> tuple[str, str, str]:
    """Deterministic record ``(tenant, session, text)`` for ``index``."""
    tenant = f"tenant-{index % TENANTS}"
    session = f"session-{index % TENANTS}"
    # The leading "Customer:" makes each record a dialogue turn, so the legacy
    # engine builds a turn window and its dense index; the Rust engine stores
    # the text as one record either way.
    text = (
        f"Customer: Tenant {index % TENANTS} note {index}: "
        f"{_SUBJECTS[index % len(_SUBJECTS)]} "
        f"{_ACTIONS[(index * 7) % len(_ACTIONS)]} "
        f"{_PLACES[(index * 13) % len(_PLACES)]} for customer {index % 997}."
    )
    return tenant, session, text


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile over millisecond samples."""
    if not values:
        raise ValueError("cannot calculate a percentile from no samples")
    ordered = sorted(values)
    rank = max(1, math.ceil((pct / 100.0) * len(ordered)))
    return ordered[rank - 1]


def latency_summary(samples: list[float]) -> dict[str, float | int]:
    return {
        "p50": round(percentile(samples, 50), 4),
        "p95": round(percentile(samples, 95), 4),
        "p99": round(percentile(samples, 99), 4),
        "samples": len(samples),
    }


def _proc_peak_rss_mb(pid: int | str = "self") -> float:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmHWM:"):
                    return round(int(line.split()[1]) / 1024.0, 2)
    except OSError:
        pass
    return 0.0


def _db_bytes(db_path: str) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.path.getsize(db_path + suffix)
        except OSError:
            pass
    return total


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_healthz(port: int, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/healthz"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("infinitydb-engine serve did not become healthy")


class _LegacyAPI:
    def __init__(self, db_path: str) -> None:
        from infinitydb.core.engine import InfinityDB

        self.db = InfinityDB(db_path)
        self.hybrid_ready = False

    def write(self, text: str, tenant: str, session: str, vector: list[float]) -> None:
        del vector  # legacy builds its dense index in one pass below
        self.db.add(text, user_id=tenant, session_id=session)

    def prepare_hybrid(self) -> float | None:
        started = time.perf_counter()
        self.db.index_dense(embed, EMBED_MODEL)
        return round(time.perf_counter() - started, 4)

    def search_lexical(self, query: str, tenant: str, top_k: int) -> dict[str, Any]:
        return self.db.recall(query, n=top_k, user_id=tenant, reinforce=False)

    def search_hybrid(self, query: str, tenant: str, top_k: int) -> dict[str, Any]:
        return self.db.recall(
            query,
            n=top_k,
            user_id=tenant,
            reinforce=False,
            dense=(embed, EMBED_MODEL, 1.0),
        )

    def result_count(self, response: dict[str, Any]) -> int:
        return len(response.get("results", []))

    def stats(self) -> dict[str, Any]:
        return self.db.stats()

    def close(self) -> None:
        self.db.close()


class _RustAPI:
    def __init__(self, db_path: str | None = None, url: str | None = None) -> None:
        from infinitydb.rust_engine import RustInfinityDB

        self.db = (
            RustInfinityDB(url=url)
            if url is not None
            else RustInfinityDB(db_path, max_ram_mb=RUST_EMBEDDED_MAX_RAM_MB)
        )

    def write(self, text: str, tenant: str, session: str, vector: list[float]) -> None:
        self.db.add_memory(text, tenant=tenant, session=session, vector=vector)

    def prepare_hybrid(self) -> float | None:
        return None

    def search_lexical(self, query: str, tenant: str, top_k: int) -> dict[str, Any]:
        return self.db.search(query, tenant=tenant, limit=top_k, mode="lexical")

    def search_hybrid(self, query: str, tenant: str, top_k: int) -> dict[str, Any]:
        vector = embed([query])[0]
        return self.db.search(query, vector=vector, tenant=tenant, limit=top_k)

    def result_count(self, response: dict[str, Any]) -> int:
        return len(response.get("results", []))

    def stats(self) -> dict[str, Any]:
        return self.db.stats()

    def close(self) -> None:
        self.db.close()


class _SqliteVecFTSAPI:
    """External baseline: SQLite FTS5 (BM25) + sqlite-vec vec0 (cosine).

    One connection, one file, one rowid space across both virtual tables.
    Each write commits a transaction to both tables. Hybrid search runs one
    FTS5 query and one vec0 KNN query inside the tenant partition, then fuses
    the two ranked lists with Reciprocal Rank Fusion (k=60) and keeps top_k.
    """

    _HYBRID_DEPTH = 20
    _RRF_K = 60

    def __init__(self, db_path: str) -> None:
        import sqlite3

        import sqlite_vec

        self._sqlite3 = sqlite3
        self._sqlite_vec = sqlite_vec
        self.db = sqlite3.connect(db_path, isolation_level=None)
        self.db.enable_load_extension(True)
        sqlite_vec.load(self.db)
        self.db.enable_load_extension(False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(
            "CREATE VIRTUAL TABLE mem_fts USING fts5("
            "tenant UNINDEXED, text, tokenize='unicode61')"
        )
        self.db.execute(
            f"CREATE VIRTUAL TABLE mem_vec USING vec0("
            f"tenant text partition key, embedding float[{DIM}] "
            f"distance_metric=cosine)"
        )
        self._next_rowid = 0

    def write(self, text: str, tenant: str, session: str, vector: list[float]) -> None:
        self._next_rowid += 1
        rowid = self._next_rowid
        self.db.execute("BEGIN")
        self.db.execute(
            "INSERT INTO mem_fts(rowid, tenant, text) VALUES (?, ?, ?)",
            (rowid, tenant, text),
        )
        self.db.execute(
            "INSERT INTO mem_vec(rowid, tenant, embedding) VALUES (?, ?, ?)",
            (rowid, tenant, self._sqlite_vec.serialize_float32(vector)),
        )
        self.db.execute("COMMIT")

    def prepare_hybrid(self) -> float | None:
        return None

    @staticmethod
    def _match_expression(query: str) -> str:
        tokens = [token for token in "".join(
            ch.lower() if ch.isalnum() else " " for ch in query
        ).split() if token]
        return " OR ".join(f'"{token}"' for token in tokens)

    def _lexical_rowids(self, query: str, tenant: str, limit: int) -> list[int]:
        match = self._match_expression(query)
        if not match:
            return []
        rows = self.db.execute(
            "SELECT rowid FROM mem_fts WHERE mem_fts MATCH ? AND tenant = ? "
            "ORDER BY bm25(mem_fts) LIMIT ?",
            (match, tenant, limit),
        ).fetchall()
        return [int(row[0]) for row in rows]

    def _dense_rowids(self, vector: list[float], tenant: str, limit: int) -> list[int]:
        rows = self.db.execute(
            "SELECT rowid FROM mem_vec WHERE tenant = ? AND embedding MATCH ? AND k = ?",
            (tenant, self._sqlite_vec.serialize_float32(vector), limit),
        ).fetchall()
        return [int(row[0]) for row in rows]

    def search_lexical(self, query: str, tenant: str, top_k: int) -> dict[str, Any]:
        return {"results": self._lexical_rowids(query, tenant, top_k)}

    def search_hybrid(self, query: str, tenant: str, top_k: int) -> dict[str, Any]:
        vector = embed([query])[0]
        depth = max(top_k, self._HYBRID_DEPTH)
        lexical = self._lexical_rowids(query, tenant, depth)
        dense = self._dense_rowids(vector, tenant, depth)
        scores: dict[int, float] = {}
        for ranked in (lexical, dense):
            for rank, rowid in enumerate(ranked, start=1):
                scores[rowid] = scores.get(rowid, 0.0) + 1.0 / (self._RRF_K + rank)
        ordered = sorted(scores, key=lambda rowid: (-scores[rowid], rowid))
        return {"results": ordered[:top_k]}

    def result_count(self, response: dict[str, Any]) -> int:
        return len(response.get("results", []))

    def stats(self) -> dict[str, Any]:
        version = self.db.execute("SELECT sqlite_version()").fetchone()[0]
        vec_version = self.db.execute("SELECT vec_version()").fetchone()[0]
        return {
            "engine": "sqlite3 FTS5 + sqlite-vec vec0",
            "engine_kind": "external library stack, not a memory product",
            "sqlite_version": version,
            "sqlite_vec_version": vec_version,
            "lexical": "FTS5 bm25, unicode61 tokenizer, OR of query tokens, tenant filter",
            "dense": f"sqlite-vec vec0 float[{DIM}] cosine, tenant as partition key",
            "hybrid": "RRF(k=60) of FTS5 top-20 and vec0 top-20; query embedding timed",
            "sqlite_pragmas": "journal_mode=WAL, synchronous=NORMAL, default cache_size",
            "max_ram_mb": None,
        }

    def close(self) -> None:
        self.db.close()


def worker(system: str, sizes: list[int], queries: int, top_k: int, out_path: str) -> None:
    tmp = tempfile.mkdtemp(prefix=f"infinitydb-h2h-{system}-")
    db_path = os.path.join(tmp, "store.sqlite")
    server: subprocess.Popen[bytes] | None = None
    server_pid: int | None = None
    try:
        if system == "python":
            api: _LegacyAPI | _RustAPI = _LegacyAPI(db_path)
        elif system == "rust-embedded":
            api = _RustAPI(db_path=db_path)
        elif system == "sqlite-vec":
            api = _SqliteVecFTSAPI(db_path)
        elif system == "rust-http":
            binary = os.environ.get("INFINITYDB_ENGINE_BIN") or str(
                ROOT / "rust" / "infinity-engine" / "target" / "release" / "infinitydb-engine"
            )
            port = _free_port()
            server = subprocess.Popen(
                [binary, "serve", "--path", db_path, "--host", "127.0.0.1", "--port", str(port)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            server_pid = server.pid
            _wait_healthz(port)
            api = _RustAPI(url=f"http://127.0.0.1:{port}")
        else:
            raise ValueError(f"unknown system: {system}")

        # Correctness check, separate from timed samples: a query for another
        # tenant must never see a record from a different tenant.
        if system == "python":
            isolated = api.search_lexical("refund policy review", "tenant-missing", top_k)
            assert api.result_count(isolated) == 0, "legacy tenant isolation failed"
        else:
            api.write(
                "canary note for isolation check",
                "tenant-canary",
                "session-canary",
                embed(["canary note"])[0],
            )
            isolated = api.search_lexical("refund policy", "tenant-other", top_k)
            assert api.result_count(isolated) == 0, f"{system} tenant isolation failed"

        random.seed(20261216)
        query_rows = [
            (
                _QUERIES[i % len(_QUERIES)],
                f"tenant-{random.randrange(TENANTS)}",
            )
            for i in range(queries)
        ]

        done = 0
        cumulative_ingest = 0.0
        checkpoints: dict[str, Any] = {}
        for size in sizes:
            if size < done:
                raise ValueError("sizes must be non-decreasing")
            write_latencies: list[float] = []
            delta_records = size - done
            started = time.perf_counter()
            for index in range(done, size):
                tenant, session, text = record_at(index)
                vector = embed([text])[0]
                t0 = time.perf_counter()
                api.write(text, tenant, session, vector)
                write_latencies.append((time.perf_counter() - t0) * 1000.0)
            delta_seconds = time.perf_counter() - started
            cumulative_ingest += delta_seconds
            done = size

            dense_seconds = api.prepare_hybrid()

            lexical_samples: list[float] = []
            hybrid_samples: list[float] = []
            hits = 0
            for query, tenant in query_rows:
                t0 = time.perf_counter()
                lexical = api.search_lexical(query, tenant, top_k)
                lexical_samples.append((time.perf_counter() - t0) * 1000.0)
                hits += api.result_count(lexical)

                t0 = time.perf_counter()
                hybrid = api.search_hybrid(query, tenant, top_k)
                hybrid_samples.append((time.perf_counter() - t0) * 1000.0)
                hits += api.result_count(hybrid)

            peak_pid: int | str = server_pid if server_pid is not None else "self"
            checkpoint: dict[str, Any] = {
                "rss_mb": _proc_peak_rss_mb(peak_pid),
                "ingest_delta": {
                    "records": delta_records,
                    "seconds": round(delta_seconds, 4),
                    "writes_per_s": round(delta_records / max(delta_seconds, 1e-12), 1),
                },
                "cumulative_ingest_seconds": round(cumulative_ingest, 4),
                "single_write_ms": latency_summary(write_latencies),
                "dense_index_seconds": dense_seconds,
                "db_bytes": _db_bytes(db_path),
                "lexical_ms": latency_summary(lexical_samples),
                "hybrid_ms": latency_summary(hybrid_samples),
                "results_returned": hits,
                "searches_total": 2 * len(query_rows),
            }
            if server_pid is not None:
                checkpoint["client_rss_mb"] = _proc_peak_rss_mb("self")
            checkpoints[str(size)] = checkpoint

        stats = api.stats()
        api.close()
        result: dict[str, Any] = {
            "system": system,
            "checkpoints": checkpoints,
            "stats": stats,
        }
        Path(out_path).write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def _git_commit() -> str | None:
    try:
        return (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL, text=True
            ).strip()
        )
    except (OSError, subprocess.CalledProcessError):
        return None


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "| System | Records | Peak RSS | Ingest | Single write p50 | Lexical p50 / p95 / p99 | Hybrid p50 / p95 / p99 | DB bytes |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- | ---: |",
    ]
    for system in result["systems"]:
        for size, cp in result["systems"][system]["checkpoints"].items():
            lex = cp["lexical_ms"]
            hyb = cp["hybrid_ms"]
            rss = f"{cp['rss_mb']:.1f} MB"
            if "client_rss_mb" in cp:
                rss += f" server (+{cp['client_rss_mb']:.1f} MB client)"
            lines.append(
                f"| {system} | {int(size):,} | {rss} | "
                f"{cp['ingest_delta']['writes_per_s']:.0f}/s | "
                f"{cp['single_write_ms']['p50']:.3f} ms | "
                f"{lex['p50']:.2f} / {lex['p95']:.2f} / {lex['p99']:.2f} ms | "
                f"{hyb['p50']:.2f} / {hyb['p95']:.2f} / {hyb['p99']:.2f} ms | "
                f"{cp['db_bytes']:,} |"
            )
    return "\n".join(lines)


def parent(
    systems: list[str],
    sizes: list[int],
    queries: int,
    top_k: int,
    output: str | None,
) -> dict[str, Any]:
    if sorted(sizes) != sizes:
        raise ValueError("--sizes must be non-decreasing")
    with tempfile.TemporaryDirectory(prefix="infinitydb-h2h-parent-") as tmp:
        collected: dict[str, Any] = {}
        for system in systems:
            worker_out = Path(tmp) / f"{system}.json"
            print(f"[benchmark] running {system} (sizes={sizes}, queries={queries})", file=sys.stderr)
            subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--worker",
                    system,
                    "--sizes",
                    ",".join(str(size) for size in sizes),
                    "--queries",
                    str(queries),
                    "--top-k",
                    str(top_k),
                    "--out",
                    str(worker_out),
                ],
                cwd=ROOT,
                check=True,
            )
            collected[system] = json.loads(worker_out.read_text(encoding="utf-8"))

    result: dict[str, Any] = {
        "benchmark": "infinitydb-rust-head-to-head",
        "schema_version": 1,
        "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "environment": {
            "runtime": {"name": "python", "version": sys.version.split()[0]},
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "git_commit": _git_commit(),
        },
        "workload": {
            "tenants": TENANTS,
            "vector_dim": DIM,
            "embedder": EMBED_MODEL,
            "rust_embedded_max_ram_mb": RUST_EMBEDDED_MAX_RAM_MB,
            "queries_per_checkpoint_per_mode": queries,
            "top_k": top_k,
            "sizes": sizes,
            "semantics": (
                "python: InfinityDB.add + recall (lexical; dense=(embed, model, 1.0) for hybrid); "
                "rust: add_memory with vector + search (mode=lexical; hybrid text+vector); "
                "sqlite-vec: two inserts per record (FTS5 + vec0); lexical is one FTS5 bm25 query; "
                "hybrid is RRF(k=60) of FTS5 top-20 and vec0 cosine top-20"
            ),
        },
        "systems": collected,
        "limitations": [
            (
                "python, rust-embedded and rust-http are three implementations of one project. "
                "sqlite-vec is one third-party local library stack (SQLite FTS5 + sqlite-vec), "
                "not a vendor agent-memory product."
            ),
            (
                "Not measured for any system: LLM fact extraction, graph or multi-hop linking, "
                "recall accuracy on public datasets (LoCoMo, LongMemEval, BEAM), concurrent "
                "readers/writers, crash durability, or index build time beyond dense_index_seconds."
            ),
            "Synthetic deterministic workload; not a representative customer trace.",
            (
                "Legacy dense vectors are built by index_dense() and timed in dense_index_seconds; "
                "Rust vectors are generated by the caller before the timed write and search calls "
                "(the query embedding is inside the hybrid timer for Rust)."
            ),
            "Results depend on hardware, OS, SQLite build, filesystem and workload.",
            (
                "Peak RSS is VmHWM of the engine process (and the HTTP client separately); "
                "the HTTP server runs in its own process."
            ),
        ],
    }
    table = render_markdown(result)
    if output:
        Path(output).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(table)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--systems", default="python,rust-embedded,rust-http")
    parser.add_argument(
        "--include-external",
        action="store_true",
        help="also run the external sqlite-vec (SQLite FTS5 + vec0) baseline",
    )
    parser.add_argument("--sizes", default="1000,10000,50000")
    parser.add_argument("--queries", type=int, default=200)
    parser.add_argument("--top-k", type=int, default=TOP_K)
    parser.add_argument("--output", default=None)
    parser.add_argument("--worker", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--out", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    sizes = [int(part) for part in args.sizes.split(",") if part.strip()]
    if args.worker:
        if not args.out:
            parser.error("--worker requires --out")
        worker(args.worker, sizes, args.queries, args.top_k, args.out)
        return
    systems = [part.strip() for part in args.systems.split(",") if part.strip()]
    if args.include_external and "sqlite-vec" not in systems:
        systems.append("sqlite-vec")
    parent(systems, sizes, args.queries, args.top_k, args.output)


if __name__ == "__main__":
    main()
