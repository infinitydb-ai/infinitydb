"""InfinityDB Model Context Protocol (MCP) Server.

Enables Claude Desktop, Claude Code, Cursor, Windsurf, and other MCP hosts to use
InfinityDB as long-term memory over JSON-RPC 2.0 stdio.

Zero external dependencies: the transport is stdin/stdout, the store is SQLite.

Tools:
    recall_memory   scoped recall (session / entity / point-in-time, token budget)
    add_memory      ingest a conversation turn or note
    get_persona     resolved preference profile for a user
    correct_fact    mark one fact as superseded by another (bi-temporal correction)
    forget          erase everything stored for a user
    add_policy      governance rule surfaced during recall
    verify_proof    check the SHA-256 provenance chain of a fact
    stats           layer counts for the active database
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict
from urllib.parse import parse_qs, urlparse

from infinitydb import audit
from infinitydb.core.engine import InfinityDB

SERVER_NAME = "infinitydb"
# Must match pyproject.toml: MCP hosts display this, and a stale value makes an
# installed server look older than the package it came from.
SERVER_VERSION = "1.6.0"

def default_db_path() -> str:
    """Absolute by default, in the same place `infinitydb.capture` writes.

    A relative default resolved against the host's working directory, which for
    GUI hosts is somewhere the user never chose — and it meant auto-captured
    turns landed in a different store than the one MCP read. Both now default to
    ``~/.infinitydb/memory.db``; ``INFINITYDB_PATH`` still overrides, and a
    relative path there is honoured deliberately, not by accident.
    """
    return os.environ.get("INFINITYDB_PATH") or os.path.expanduser("~/.infinitydb/memory.db")


def open_db(path: str) -> InfinityDB:
    if path != ":memory:":
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
    # Opt-in: INFINITYDB_BACKEND=rust serves the flat memory tools from the
    # Rust unified engine; it falls back to the legacy engine with a warning
    # when the shared library is not built. L0-L6 tools then raise clearly.
    backend = os.environ.get("INFINITYDB_BACKEND", "python").strip().lower() or "python"
    return InfinityDB(path, backend=backend)


DB_PATH = default_db_path()
db = open_db(DB_PATH)

TOOLS = [
    {
        "name": "recall_memory",
        "description": (
            "Recall long-term memory. Scope it with session_id (one conversation or "
            "project) and/or entities (names, products) — scoped recall matches a "
            "single-conversation store instead of competing with every other chat."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to recall."},
                "user_id": {"type": "string", "default": "default"},
                "session_id": {
                    "type": "string",
                    "description": "Restrict to one session, project, or conversation.",
                },
                "entities": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Only recall memories mentioning every one of these.",
                },
                "as_of": {
                    "type": "number",
                    "description": "Unix time: answer as the store looked then (excludes later facts).",
                },
                "top_k": {"type": "integer", "default": 8},
                "budget_tokens": {
                    "type": "integer",
                    "description": "Hard cap on returned words.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "add_memory",
        "description": (
            "Store a conversation turn, decision, or note. Facts are extracted "
            "deterministically on write; no model call is made."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "user_id": {"type": "string", "default": "default"},
                "session_id": {"type": "string", "description": "Conversation or project id."},
                "timestamp": {"type": "number", "description": "Unix event time (default: now)."},
                "importance": {"type": "number", "default": 0.9},
            },
            "required": ["content"],
        },
    },
    {
        "name": "get_persona",
        "description": "Resolved preference profile (identity, role, employer, preferences) for a user.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "default": "default"},
                "summary": {
                    "type": "boolean",
                    "default": False,
                    "description": "Return a one-paragraph profile instead of the key/value map.",
                },
            },
            "required": ["user_id"],
        },
    },
    {
        "name": "correct_fact",
        "description": (
            "Mark a stored fact as superseded by a newer one. The old fact stays "
            "readable at earlier as_of times; later reads no longer return it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_atom_id": {"type": "string"},
                "new_atom_id": {"type": "string"},
                "user_id": {"type": "string", "default": "default"},
            },
            "required": ["old_atom_id", "new_atom_id"],
        },
    },
    {
        "name": "forget",
        "description": "Erase all memory for one user. Returns per-layer deletion counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "confirm": {
                    "type": "boolean",
                    "description": "Must be true; guards against accidental erasure.",
                },
            },
            "required": ["user_id", "confirm"],
        },
    },
    {
        "name": "add_policy",
        "description": "Add a governance rule or SOP that recall surfaces to the agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rule": {"type": "string"},
                "domain": {"type": "string", "default": "security"},
                "priority": {"type": "number", "default": 1.0},
            },
            "required": ["rule"],
        },
    },
    {
        "name": "verify_proof",
        "description": "Return the SHA-256 provenance record for an atomic fact.",
        "inputSchema": {
            "type": "object",
            "properties": {"atom_id": {"type": "string"}},
            "required": ["atom_id"],
        },
    },
    {
        "name": "audit_export",
        "description": (
            "Export this user's memory as a tamper-evident audit bundle: every fact "
            "with its proof hash, source digest and a hash chain. Hand it to someone "
            "who does not trust you; they can verify it offline with audit_verify."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "default": "default"},
                "include_text": {
                    "type": "boolean", "default": True,
                    "description": "false exports digests only, no fact text.",
                },
            },
        },
    },
    {
        "name": "audit_verify",
        "description": (
            "Verify an audit bundle offline. Pass `anchor` (a digest recorded earlier, "
            "e.g. in a git commit) to also prove the record has not changed since."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bundle": {"type": "object", "description": "The bundle from audit_export."},
                "anchor": {"type": "string", "description": "Previously recorded digest."},
            },
            "required": ["bundle"],
        },
    },
    {
        "name": "erase_with_receipt",
        "description": (
            "Erase a user's memory and return a receipt naming the pre-erasure bundle "
            "digest and per-layer deletion counts, for GDPR-style deletion evidence."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "default": "default"},
                "confirm": {"type": "boolean", "default": False},
            },
            "required": ["confirm"],
        },
    },
    {
        "name": "entity_graph",
        "description": (
            "Follow typed relation edges out of an entity (works_at, lives_in, "
            "studied_at, likes, dislikes). hops=2 also follows entities that "
            "share an object, which is how two people in one memory connect."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "entity": {"type": "string"},
                "user_id": {"type": "string", "default": "default"},
                "hops": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                "limit": {"type": "integer", "default": 50},
            },
            "required": ["entity"],
        },
    },
    {
        "name": "contradictions",
        "description": (
            "Audit trail of superseded facts: what was replaced, by what, and "
            "when. Nothing is deleted, so as_of recall still sees the history."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string", "default": "default"},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "stats",
        "description": "Counts per memory layer for the active database.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "infinitydb_add_procedure",
        "description": (
            "Store a replayable procedure: a trigger pattern and an ordered list of "
            "steps. It becomes a normal memory (provable, supersedable, decaying) and "
            "is routed to the static zone so it stays in the cached prefix."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "trigger_pattern": {"type": "string", "description": "What the procedure answers."},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered steps, 1 to 20.",
                },
                "user_id": {"type": "string", "default": "default"},
            },
            "required": ["trigger_pattern", "steps"],
        },
    },
    {
        "name": "infinitydb_reinforce",
        "description": (
            "Record whether a memory helped on a real task. success=true promotes it to "
            "verified and bumps a procedure's success count; false demotes it to inferred, "
            "which decays faster. Never rewrites the provenance hash."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "atom_id": {"type": "string"},
                "success": {"type": "boolean"},
                "user_id": {"type": "string"},
            },
            "required": ["atom_id", "success"],
        },
    },
    {
        "name": "infinitydb_link_atoms",
        "description": (
            "Record a typed edge between two memories: caused_by, part_of or "
            "requires_skill. Neither atom is modified."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_atom_id": {"type": "string"},
                "target_atom_id": {"type": "string"},
                "relation": {
                    "type": "string",
                    "enum": ["caused_by", "part_of", "requires_skill"],
                    "default": "caused_by",
                },
                "user_id": {"type": "string", "default": "default"},
            },
            "required": ["source_atom_id", "target_atom_id"],
        },
    },
    {
        "name": "infinitydb_as_of",
        "description": (
            "Point-in-time recall with both clocks: what was true at as_of, and what the "
            "store had learned by recorded_before. Omit either to leave that clock open."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "user_id": {"type": "string", "default": "default"},
                "as_of": {"type": "number", "description": "Unix event time."},
                "recorded_before": {
                    "type": "number",
                    "description": "Unix transaction time: ignore what we learned later.",
                },
                "top_k": {"type": "integer", "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "infinitydb_consolidate",
        "description": (
            "Run one deterministic consolidation pass now: fold duplicates, promote "
            "repeated facts, cold-archive stale single mentions. Idempotent, no model call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "tau": {"type": "number", "default": 0.05, "description": "Retention floor."},
            },
        },
    },
]


def _text(payload: Any) -> Dict[str, Any]:
    body = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
    return {"content": [{"type": "text", "text": body}]}


def _render(results: list[dict[str, Any]]) -> str:
    """One memory per line, with its event date and id, for an agent to cite."""
    from datetime import datetime

    lines = []
    for item in results:
        day = datetime.fromtimestamp(item["ts"]).strftime("%d %B %Y")
        lines.append(f"[{day}] ({item['id']}) {item['fact']}")
    return "\n".join(lines) if lines else "No matching memories."


def handle_call_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if name == "recall_memory":
        result = db.recall(
            str(arguments.get("query", "")),
            n=int(arguments.get("top_k", 8)),
            user_id=arguments.get("user_id", "default"),
            as_of=arguments.get("as_of"),
            reinforce=False,
            session_id=arguments.get("session_id"),
            entities=arguments.get("entities"),
            budget_tokens=arguments.get("budget_tokens"),
        )
        return _text(
            {
                "memories": _render(result["results"]),
                "count": len(result["results"]),
                "policies": [p["rule"] for p in result.get("policies", [])],
            }
        )

    if name == "add_memory":
        ts = arguments.get("timestamp")
        log_id = db.add(
            str(arguments.get("content", "")),
            user_id=arguments.get("user_id", "default"),
            session_id=arguments.get("session_id"),
            importance=float(arguments.get("importance", 0.9)),
            ts=ts,
        )
        return _text({"status": "ok", "log_id": log_id})

    if name == "get_persona":
        user_id = arguments.get("user_id", "default")
        if arguments.get("summary"):
            return _text({"summary": db.persona_summary(user_id)})
        return _text(db.get_persona(user_id=user_id))

    if name == "correct_fact":
        relation = db.supersede_fact(
            str(arguments["old_atom_id"]),
            str(arguments["new_atom_id"]),
            arguments.get("user_id", "default"),
        )
        return _text({"status": "ok", "relation": relation})

    if name == "forget":
        if arguments.get("confirm") is not True:
            return {
                "isError": True,
                "content": [{"type": "text", "text": "forget requires confirm: true"}],
            }
        return _text(db.delete_user(str(arguments["user_id"])))

    if name == "add_policy":
        policy_id = db.add_policy(
            str(arguments.get("rule", "")),
            domain=arguments.get("domain", "security"),
            priority=float(arguments.get("priority", 1.0)),
        )
        return _text({"status": "ok", "policy_id": policy_id})

    if name == "verify_proof":
        proof = db.get_proof(str(arguments.get("atom_id", "")))
        if proof is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": "no proof record for that atom"}],
            }
        return _text(proof)

    if name == "audit_export":
        return _text(audit.export_bundle(
            db,
            user_id=str(arguments.get("user_id", "default")),
            include_text=bool(arguments.get("include_text", True)),
        ))

    if name == "audit_verify":
        bundle = arguments.get("bundle")
        if isinstance(bundle, str):
            try:
                bundle = json.loads(bundle)
            except json.JSONDecodeError as exc:
                return {"isError": True,
                        "content": [{"type": "text", "text": f"bundle is not JSON: {exc}"}]}
        if not isinstance(bundle, dict):
            return {"isError": True,
                    "content": [{"type": "text", "text": "bundle must be an object"}]}
        report = audit.verify_bundle(bundle, anchor=arguments.get("anchor"))
        return _text(report) if report["ok"] else {
            "isError": True, "content": [{"type": "text", "text": json.dumps(report)}]}

    if name == "erase_with_receipt":
        if not arguments.get("confirm"):
            return {"isError": True,
                    "content": [{"type": "text", "text": "pass confirm=true to erase"}]}
        return _text(audit.erase_with_receipt(
            db, user_id=str(arguments.get("user_id", "default")), confirm=True))

    if name == "entity_graph":
        paths = db.relations(
            str(arguments.get("entity", "")),
            user_id=arguments.get("user_id", "default"),
            hops=int(arguments.get("hops", 1)),
            limit=int(arguments.get("limit", 50)),
        )
        rendered = "\n".join(
            f"hop {p['hop']} ({p['direction']}): {p['subject']} —{p['predicate']}→ {p['object']}"
            for p in paths
        )
        return _text({"paths": rendered or "No typed relations.", "count": len(paths)})

    if name == "contradictions":
        conflicts = db.contradictions(
            arguments.get("user_id", "default"),
            limit=int(arguments.get("limit", 20)),
        )
        return _text({"contradictions": conflicts, "count": len(conflicts)})

    if name == "stats":
        return _text(db.stats())

    if name == "infinitydb_add_procedure":
        atom_id = db.add_procedure(
            str(arguments.get("trigger_pattern", "")),
            [str(step) for step in arguments.get("steps") or []],
            user_id=str(arguments.get("user_id") or "default"),
        )
        return _text({"status": "ok", "atom_id": atom_id})

    if name == "infinitydb_reinforce":
        outcome = db.reinforce(
            str(arguments.get("atom_id", "")),
            bool(arguments.get("success")),
            user_id=arguments.get("user_id") or None,
        )
        return _text(outcome)

    if name == "infinitydb_link_atoms":
        edge_id = db.link_facts(
            str(arguments.get("source_atom_id", "")),
            str(arguments.get("target_atom_id", "")),
            str(arguments.get("relation") or "caused_by"),
            user_id=str(arguments.get("user_id") or "default"),
        )
        return _text({"status": "ok", "edge_id": edge_id})

    if name == "infinitydb_as_of":
        result = db.recall(
            str(arguments.get("query", "")),
            n=int(arguments.get("top_k", 8)),
            user_id=str(arguments.get("user_id") or "default"),
            as_of=arguments.get("as_of"),
            recorded_before=arguments.get("recorded_before"),
            reinforce=False,
        )
        return _text(
            {
                "memories": _render(result["results"]),
                "count": len(result["results"]),
            }
        )

    if name == "infinitydb_consolidate":
        report = db.consolidate(
            user_id=arguments.get("user_id") or None,
            tau=float(arguments.get("tau", 0.05)),
        )
        return _text(report)

    return {"isError": True, "content": [{"type": "text", "text": f"Unknown tool: {name}"}]}


def handle_request(req: Dict[str, Any]) -> Dict[str, Any] | None:
    """One JSON-RPC request to one response, or None for a notification.

    Both transports share this so stdio and SSE cannot drift apart in what they
    answer — the difference is the pipe, not the protocol.
    """
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    if method and str(method).startswith("notifications/"):
        return None
    try:
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": handle_call_tool(
                    str(params.get("name", "")), params.get("arguments") or {}
                ),
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method '{method}' not found"},
        }
    except Exception as exc:  # a tool error must not kill the transport
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32603, "message": str(exc)},
        }


def run_stdio() -> None:
    """Run the stdio loop for MCP clients that spawn a process."""
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"parse error: {exc}"},
            }
        else:
            response = handle_request(request)
        if response is None:
            continue
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


class _SseBroker:
    """Open SSE streams, one queue each, so a POST can answer on its stream."""

    def __init__(self) -> None:
        self._queues: dict[str, "queue.Queue[str | None]"] = {}
        self._lock = threading.Lock()
        self._counter = 0

    def open(self) -> tuple[str, "queue.Queue[str | None]"]:
        with self._lock:
            self._counter += 1
            session_id = f"s{self._counter}-{os.urandom(4).hex()}"
            stream: "queue.Queue[str | None]" = queue.Queue()
            self._queues[session_id] = stream
            return session_id, stream

    def close(self, session_id: str) -> None:
        with self._lock:
            self._queues.pop(session_id, None)

    def push(self, session_id: str, payload: str) -> bool:
        with self._lock:
            stream = self._queues.get(session_id)
        if stream is None:
            return False
        stream.put(payload)
        return True


def _make_sse_handler(broker: _SseBroker, lock: threading.Lock) -> type:
    """The MCP SSE transport: ``GET /sse`` streams, ``POST /messages`` answers.

    This is the HTTP+SSE binding the MCP specification used before streamable
    HTTP: the client opens the stream, receives an ``endpoint`` event naming a
    session, and POSTs JSON-RPC to that session. Implemented on ``http.server``
    so the zero-dependency promise survives an HTTP transport.
    """

    class SseHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # keep host logs readable
            pass

        def do_GET(self) -> None:  # noqa: N802 - http.server naming
            parsed = urlparse(self.path)
            if parsed.path != "/sse":
                self.send_error(404, "use /sse")
                return
            session_id, stream = broker.open()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                self.wfile.write(
                    f"event: endpoint\ndata: /messages?session_id={session_id}\n\n".encode()
                )
                self.wfile.flush()
                while True:
                    try:
                        message = stream.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if message is None:
                        break
                    self.wfile.write(f"event: message\ndata: {message}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                broker.close(session_id)

        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            parsed = urlparse(self.path)
            if parsed.path != "/messages":
                self.send_error(404, "use /messages")
                return
            session_id = (parse_qs(parsed.query).get("session_id") or [""])[0]
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b"{}"
            try:
                request = json.loads(body)
            except json.JSONDecodeError as exc:
                self.send_error(400, f"bad JSON: {exc}")
                return
            with lock:
                response = handle_request(request)
            if response is not None:
                broker.push(session_id, json.dumps(response))
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return SseHandler


def run_sse(host: str = "127.0.0.1", port: int = 8765) -> None:
    """Serve MCP over HTTP+SSE until interrupted."""
    broker = _SseBroker()
    lock = threading.Lock()
    httpd = ThreadingHTTPServer((host, int(port)), _make_sse_handler(broker, lock))
    httpd.daemon_threads = True
    print(
        f"InfinityDB MCP (SSE) on http://{host}:{int(port)}/sse  db={DB_PATH}",
        file=sys.stderr,
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    """Console entry point: ``infinitydb-mcp [--transport stdio|sse] …``."""
    global DB_PATH, db
    parser = argparse.ArgumentParser(
        prog="infinitydb-mcp",
        description="InfinityDB MCP server (stdio by default, or HTTP+SSE).",
    )
    parser.add_argument("--transport", choices=("stdio", "sse"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--db",
        default=None,
        help="Memory database path (default: $INFINITYDB_PATH or ~/.infinitydb/memory.db).",
    )
    args = parser.parse_args(argv)
    if args.db:
        DB_PATH = args.db
        db = open_db(args.db)
    if args.transport == "sse":
        run_sse(args.host, args.port)
        return 0
    run_stdio()
    return 0


def run_server() -> None:
    """Backwards-compatible stdio entry point."""
    run_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
