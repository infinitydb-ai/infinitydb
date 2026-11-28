"""Step 3: MCP surface — Sprint 3 tools and the HTTP+SSE transport.

The SSE test spawns the server as a host would and speaks the transport over a
real socket: GET /sse for the stream, POST /messages for the request. It is
slower than calling ``handle_request`` (those tests are below it) and that is
the point — the transport, not the dispatcher, is what usually breaks.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from infinitydb import InfinityDB

ROOT = Path(__file__).resolve().parents[1]

os.environ.setdefault("INFINITYDB_PATH", ":memory:")
mcp = pytest.importorskip("infinitydb.mcp_server")


@pytest.fixture()
def server_db():
    original = mcp.db
    mcp.db = InfinityDB()
    try:
        yield mcp.db
    finally:
        mcp.db.conn.close()
        mcp.db = original


def _call(name: str, arguments: dict) -> dict:
    response = mcp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    assert "error" not in response, response
    text = response["result"]["content"][0]["text"]
    return json.loads(text)


def _atom_id(db: InfinityDB, log_id: str) -> str:
    return db.conn.execute(
        "SELECT id FROM l1_atoms WHERE source_id = ?", (log_id,)
    ).fetchone()["id"]


def test_sprint3_tools_are_listed():
    response = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {tool["name"] for tool in response["result"]["tools"]}
    assert {
        "infinitydb_add_procedure",
        "infinitydb_reinforce",
        "infinitydb_link_atoms",
        "infinitydb_as_of",
        "infinitydb_consolidate",
    } <= names


def test_sprint3_tools_work_end_to_end(server_db):
    log_id = _call("add_memory", {"content": "The deploy failed on the worker.", "user_id": "mcp"})[
        "log_id"
    ]
    fact_atom = _atom_id(server_db, log_id)

    procedure = _call(
        "infinitydb_add_procedure",
        {
            "trigger_pattern": "roll back a bad deploy",
            "steps": ["stop the rollout", "revert the image"],
            "user_id": "mcp",
        },
    )["atom_id"]

    edge = _call(
        "infinitydb_link_atoms",
        {
            "source_atom_id": procedure,
            "target_atom_id": fact_atom,
            "relation": "caused_by",
            "user_id": "mcp",
        },
    )
    assert edge["status"] == "ok"

    outcome = _call("infinitydb_reinforce", {"atom_id": procedure, "success": True})
    assert outcome["epistemic"] == "verified"
    assert outcome["success_count"] == 1

    history = _call(
        "infinitydb_as_of", {"query": "deploy", "user_id": "mcp", "as_of": time.time() + 1}
    )
    assert history["count"] >= 1

    report = _call("infinitydb_consolidate", {"user_id": "mcp", "tau": 0.05})
    assert "archived" in report

    # A bad argument surfaces as a JSON-RPC error, not a dead server.
    failed = mcp.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "infinitydb_add_procedure", "arguments": {"trigger_pattern": ""}},
        }
    )
    assert failed["error"]["code"] == -32603


# ---------------------------------------------------------------------------
# SSE transport
# ---------------------------------------------------------------------------
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(port: int, deadline: float = 15.0) -> None:
    end = time.time() + deadline
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"server did not listen on port {port}")


def _read_event(response) -> list[str] | None:
    lines: list[str] = []
    while True:
        raw = response.fp.readline()
        if not raw:
            return None
        line = raw.decode("utf-8").rstrip("\r\n")
        if line == "":
            if lines:
                return lines
            continue
        lines.append(line)


def _event_data(lines: list[str]) -> str:
    return "\n".join(line[len("data: "):] for line in lines if line.startswith("data: "))


def test_sse_transport_streams_endpoint_and_answers_jsonrpc(tmp_path):
    port = _free_port()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "infinitydb.mcp_server",
            "--transport",
            "sse",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(tmp_path / "sse.db"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    conn = None
    try:
        _wait_for_port(port)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request("GET", "/sse")
        response = conn.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type") == "text/event-stream"

        first = _read_event(response)
        assert first is not None
        assert first[0] == "event: endpoint"
        endpoint = _event_data(first)
        assert endpoint.startswith("/messages?session_id=")
        session = endpoint.split("session_id=", 1)[1]

        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        post = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        post.request(
            "POST",
            f"/messages?session_id={session}",
            body=body,
            headers={"Content-Type": "application/json"},
        )
        assert post.getresponse().status == 202
        post.close()

        message = _read_event(response)
        assert message is not None
        assert message[0] == "event: message"
        payload = json.loads(_event_data(message))
        assert payload["id"] == 7
        tool_names = {tool["name"] for tool in payload["result"]["tools"]}
        assert "infinitydb_add_procedure" in tool_names
        assert "recall_memory" in tool_names
    finally:
        if conn is not None:
            conn.close()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
