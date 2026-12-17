"""What the extraction client actually puts on the wire.

No network: a local HTTP server accepts the request and records it. These tests
exist because a Cloudflare-fronted host (Groq) answered HTTP 403 ``error code:
1010`` for Python's default urllib User-Agent — indistinguishable, from the
caller's side, from a wrong key. The client must identify itself.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import pytest

from infinitydb.extraction import chat_extractor, openai_extractor


class _Recorder(BaseHTTPRequestHandler):
    record: ClassVar[dict] = {}
    reply: ClassVar[dict] = {}
    status: ClassVar[int] = 200

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        _Recorder.record = {
            "path": self.path,
            "headers": dict(self.headers.items()),
            "body": json.loads(self.rfile.read(length).decode("utf-8")),
        }
        payload = json.dumps(_Recorder.reply).encode("utf-8")
        self.send_response(_Recorder.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # keep pytest output clean
        return


@pytest.fixture()
def endpoint():
    server = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _reply(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def test_the_request_identifies_itself_and_never_defaults_to_python_urllib(
    endpoint: str,
) -> None:
    _Recorder.status = 200
    _Recorder.reply = _reply(
        json.dumps([{"fact": "Caroline works in Bristol", "category": "fact", "importance": 0.7}])
    )
    extractor = chat_extractor(base_url=endpoint, model="m", api_key="secret-key")
    facts = extractor("Caroline: I work in Bristol")

    headers = {k.lower(): v for k, v in _Recorder.record["headers"].items()}
    assert headers["authorization"] == "Bearer secret-key"
    assert headers["user-agent"].startswith("infinitydb")
    assert "python-urllib" not in headers["user-agent"].lower()
    assert _Recorder.record["path"] == "/v1/chat/completions"
    assert facts[0]["fact"] == "Caroline works in Bristol"


def test_the_openai_helper_sends_the_same_identity(endpoint: str) -> None:
    _Recorder.status = 200
    _Recorder.reply = _reply(json.dumps([{"fact": "x y z", "category": "fact"}]))
    import os

    # The helper refuses to build without a key, which is the behaviour a caller
    # wants: fail before an ingest rather than mid-run.
    with pytest.raises(RuntimeError, match="INFINITYDB_TEST_KEY"):
        openai_extractor(model="m", base_url=endpoint, api_key_env="INFINITYDB_TEST_KEY")

    os.environ["INFINITYDB_TEST_KEY"] = "k2"
    try:
        extractor = openai_extractor(
            model="m", base_url=endpoint, api_key_env="INFINITYDB_TEST_KEY"
        )
        extractor("Caroline: hello")
    finally:
        del os.environ["INFINITYDB_TEST_KEY"]
    headers = {k.lower(): v for k, v in _Recorder.record["headers"].items()}
    assert headers["user-agent"].startswith("infinitydb")
    assert headers["authorization"] == "Bearer k2"


def test_the_check_command_can_use_a_provider_named_key(
    endpoint: str, monkeypatch, capsys
) -> None:
    """`--check` is the day-one command; it must work with a non-OpenAI key name."""
    from infinitydb.extraction import main

    _Recorder.status = 200
    _Recorder.reply = _reply(json.dumps([{"fact": "x y z", "category": "fact"}]))
    monkeypatch.setenv("INFINITYDB_CHECK_KEY", "k3")
    assert main(
        [
            "--check",
            "--backend",
            "openai",
            "--base-url",
            endpoint,
            "--key-env",
            "INFINITYDB_CHECK_KEY",
        ]
    ) == 0
    headers = {k.lower(): v for k, v in _Recorder.record["headers"].items()}
    assert headers["authorization"] == "Bearer k3"
    assert "OK" in capsys.readouterr().out


def test_an_http_error_is_reported_with_its_status_and_body(endpoint: str) -> None:
    _Recorder.status = 403
    _Recorder.reply = {"error": "error code: 1010"}
    extractor = chat_extractor(base_url=endpoint, model="m", api_key="k")
    with pytest.raises(RuntimeError) as excinfo:
        extractor("Caroline: hello")
    assert "403" in str(excinfo.value)
    assert "1010" in str(excinfo.value)
