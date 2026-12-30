"""Tests for the public deletion challenge server. No browser needed."""
from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
import zipfile

import pytest

from infinitydb import challenge_server
from infinitydb.erasure import verify_receipt

pytest.importorskip("cryptography")


@pytest.fixture()
def server():
    challenge_server.STATE.hits.clear()
    challenge_server.STATE.downloads.clear()
    srv = challenge_server.make_server("127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _post(url: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url + "/api/forget",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_page_and_health(server):
    with urllib.request.urlopen(server + "/", timeout=5) as resp:
        page = resp.read().decode("utf-8")
    assert resp.status == 200
    assert "Forget me." in page
    assert "try to get it back." in page
    assert "api/forget" in page
    with urllib.request.urlopen(server + "/healthz", timeout=5) as resp:
        assert json.loads(resp.read()) == {"ok": True}


def test_forget_returns_verified_receipt_and_clean_evidence(server):
    secret = "ZEBRA4471QUARTZ locker note"
    code, body = _post(server, {"secret": secret})
    assert code == 200, body
    receipt = body["receipt"]
    assert body["verification"]["verified"] is True
    assert verify_receipt(receipt)["verified"] is True
    assert receipt["atoms"] == 1
    assert receipt["atoms_readable"] == 0
    assert receipt["key_present_now"] is False
    assert "Deleted from this store only" in body["note"]

    with urllib.request.urlopen(server + body["download"], timeout=10) as resp:
        blob = resp.read()
        assert resp.headers.get_content_type() == "application/zip"
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        names = set(archive.namelist())
        assert {"store.db", "keys.db", "receipt.json", "erasures.jsonl",
                "README.txt", "verify_receipt.py"} <= names
        for name in names:
            assert secret.encode("utf-8") not in archive.read(name), name
        assert json.loads(archive.read("receipt.json"))["digest"] == receipt["digest"]
    # Single-use download: the token is now gone.
    try:
        urllib.request.urlopen(server + body["download"], timeout=5)
        raise AssertionError("download should be single-use")
    except urllib.error.HTTPError as exc:
        assert exc.code == 404


def test_input_cap_and_validation(server):
    code, body = _post(server, {"secret": " "})
    assert code == 400 and "error" in body
    code, body = _post(server, {"secret": "x" * 201})
    assert code == 400 and "error" in body
    code, body = _post(server, {"secret": "ok fact"})
    assert code == 200
    assert code != 500


def test_rate_limit_same_client(server):
    codes = []
    for i in range(challenge_server.RATE_LIMIT + 1):
        code, _ = _post(server, {"secret": f"fact number {i}"})
        codes.append(code)
    assert codes[:challenge_server.RATE_LIMIT] == [200] * challenge_server.RATE_LIMIT
    assert codes[-1] == 429
