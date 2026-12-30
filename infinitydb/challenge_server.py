"""Public "forget me, then try to get it back" deletion challenge server.

Run locally:

    pip install "infinitydb-ai[crypto]"
    python -m infinitydb.challenge_server --port 8080

The server has no database of its own. Each POST /api/forget makes a fresh
temporary sealed vault, stores one fact, erases the entity with a receipt, and
wipes the temporary directory before it answers. The response carries a
download link for an evidence zip kept in memory for ten minutes. Secret text
is never logged.

Deploy behind an HTTPS proxy. This is a demo endpoint, not a multi-tenant
service; apply the same input cap, rate limit and auto-wipe rules on any copy.
"""
from __future__ import annotations

import argparse
import io
import json
import secrets
import shutil
import tempfile
import threading
import time
import zipfile
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from infinitydb.challenge_page import PAGE
from infinitydb.erasure import verify_receipt

MAX_BODY = 4096
MAX_SECRET = 200
MIN_SECRET = 3
RATE_LIMIT = 5
RATE_WINDOW_S = 600.0
DOWNLOAD_TTL_S = 600.0
MAX_DOWNLOADS = 200
MAX_CONCURRENT = 4

NOTE = (
    "Deleted from this store only. This does not erase copies in model provider "
    "logs or outside backups."
)

READ_ME = """InfinityDB deletion challenge - evidence bundle
=================================================

What is here
  store.db          sealed vault after erasure (SQLite)
  keys.db           keyring after key shredding (SQLite)
  receipt.json      offline-verifiable erasure receipt
  erasures.jsonl    append-only hash-chained erasure ledger
  verify_receipt.py helper that verifies the receipt with no key material

Try to recover the fact
  1. Search every byte:  grep -ri "YOUR-FACT-HERE" .
  2. Open store.db in any SQLite tool and list tables and rows.
  3. The plaintext was stored only inside the sealed store. Erasure deleted the
     per-entity data key and removed the store's temporary directory before the
     server returned.

Verify the receipt offline
  The receipt verifier needs Python 3.10+ and the package, but NOT the crypto
  extra:
      pip install infinitydb-ai
      python verify_receipt.py receipt.json

Limit
  Deleted from this store only. It does not erase model provider logs or copies
  kept outside this store. Both the sealed vault and the plaintext store keep a
  write-ahead deletion ledger: restoring an older store replays it on open. If
  an attacker rolls back the ledger too, only a published anchor catches it.
"""

VERIFY_SCRIPT = """#!/usr/bin/env python3
import json
import sys

from infinitydb.erasure import verify_receipt

if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as handle:
        receipt = json.load(handle)
    print(json.dumps(verify_receipt(receipt), indent=2, sort_keys=True))
"""


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.downloads: dict[str, tuple[bytes, float]] = {}
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT)

    def allow(self, client: str) -> bool:
        now = time.monotonic()
        with self.lock:
            q = self.hits[client]
            while q and now - q[0] > RATE_WINDOW_S:
                q.popleft()
            if len(q) >= RATE_LIMIT:
                return False
            q.append(now)
            return True

    def put_download(self, blob: bytes) -> str:
        token = secrets.token_urlsafe(18)
        now = time.monotonic()
        with self.lock:
            self._purge(now)
            if len(self.downloads) >= MAX_DOWNLOADS:
                oldest = min(self.downloads, key=lambda k: self.downloads[k][1])
                self.downloads.pop(oldest, None)
            self.downloads[token] = (blob, now + DOWNLOAD_TTL_S)
        return token

    def take_download(self, token: str) -> bytes | None:
        with self.lock:
            self._purge(time.monotonic())
            item = self.downloads.pop(token, None)
        return None if item is None else item[0]

    def _purge(self, now: float) -> None:
        expired = [k for k, (_, exp) in self.downloads.items() if exp <= now]
        for key in expired:
            self.downloads.pop(key, None)


STATE = _State()


def _run_challenge(secret: str) -> tuple[dict[str, Any], dict[str, Any], bytes]:
    """Store, erase, verify and bundle one fact. Wipes the temp dir before return."""
    from infinitydb.crypto import SovereignVault

    work = Path(tempfile.mkdtemp(prefix="infinitydb-challenge-"))
    try:
        db_path = work / "store.db"
        keys_path = work / "keys.db"
        ledger_path = work / "erasures.jsonl"
        user = "visitor"

        vault = SovereignVault(db_path, keyring_path=keys_path)
        try:
            vault.add(secret, user, facts=[secret])
            from infinitydb.erasure import ErasureAttestor

            attestor = ErasureAttestor.from_vault(vault, ledger_path)
            receipt = attestor.erase(user, reason="public-deletion-challenge")
        finally:
            vault.close()

        verification = verify_receipt(receipt)
        if not verification.get("verified"):
            raise RuntimeError("receipt did not verify")

        files: dict[str, bytes] = {}
        for name in ("store.db", "keys.db", "store.db-wal", "store.db-shm",
                     "keys.db-wal", "keys.db-shm", "erasures.jsonl"):
            path = work / name
            if path.exists():
                files[name] = path.read_bytes()
        files["receipt.json"] = (
            json.dumps(receipt, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        files["README.txt"] = READ_ME.encode("utf-8")
        files["verify_receipt.py"] = VERIFY_SCRIPT.encode("utf-8")

        secret_bytes = secret.encode("utf-8")
        for name, raw in files.items():
            if name in ("README.txt", "verify_receipt.py", "receipt.json", "erasures.jsonl"):
                continue
            if secret_bytes in raw:
                raise RuntimeError(f"erasure failed: plaintext still in {name}")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, raw in sorted(files.items()):
                archive.writestr(name, raw)
        return receipt, verification, buf.getvalue()
    finally:
        shutil.rmtree(work, ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "InfinityDBChallenge/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never log request bodies or secret text. Log method and status only.
        return

    def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:",
        )
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        self._send(code, json.dumps(payload).encode("utf-8"), "application/json")

    def _client_ip(self) -> str:
        return (
            self.headers.get("Fly-Client-IP")
            or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or self.client_address[0]
        )

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        if self.path.startswith("/download/"):
            token = self.path[len("/download/"):]
            blob = STATE.take_download(token)
            if blob is None:
                self._json(404, {"error": "download expired or already used"})
                return
            self._send(
                200,
                blob,
                "application/zip",
                {"Content-Disposition": 'attachment; filename="infinitydb-erasure-evidence.zip"'},
            )
            return
        if self.path == "/healthz":
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/api/forget":
            self._json(404, {"error": "not found"})
            return
        if not STATE.allow(self._client_ip()):
            self._json(429, {"error": "rate limit: try again in a few minutes"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_BODY:
            self._json(413, {"error": "request body too large or empty"})
            return
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "invalid JSON"})
            return
        secret = data.get("secret") if isinstance(data, dict) else None
        if not isinstance(secret, str) or not (MIN_SECRET <= len(secret.strip()) <= MAX_SECRET):
            self._json(400, {"error": f"secret must be {MIN_SECRET}-{MAX_SECRET} characters"})
            return
        secret = secret.strip()

        if not STATE.slots.acquire(blocking=False):
            self._json(503, {"error": "busy: try again in a moment"})
            return
        try:
            receipt, verification, blob = _run_challenge(secret)
        except ImportError:
            self._json(500, {"error": "server is missing the crypto extra"})
            return
        except Exception:
            # Do not include the secret or a traceback in the public response.
            self._json(500, {"error": "challenge failed; no receipt issued"})
            return
        finally:
            STATE.slots.release()

        token = STATE.put_download(blob)
        self._json(
            200,
            {
                "receipt": receipt,
                "verification": verification,
                "download": f"/download/{token}",
                "download_expires_seconds": int(DOWNLOAD_TTL_S),
                "note": NOTE,
            },
        )


def make_server(host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the InfinityDB deletion challenge server.")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)
    server = make_server(args.host, args.port)
    print(f"Deletion challenge on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
