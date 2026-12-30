"""Memory Replay is the launch demo, so it is tested like an API."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

from infinitydb import replay

ROOT = Path(__file__).resolve().parents[1]


def test_replay_reports_changes_past_state_and_proofs(capsys):
    assert replay.main([]) == 0
    out = capsys.readouterr().out
    assert "Step 1 — Remember" in out
    assert "Lisbon" in out
    assert "Berlin" in out
    assert "proof verified: true" in out
    assert "RESULT: PASS" in out
    assert "I work at Acme" in out


def test_replay_is_deterministic():
    first = replay.run()
    second = replay.run()
    assert first["ok"] is True
    assert first["state_digest"] == second["state_digest"]
    assert first["history"] == second["history"]
    assert first["answers"] == second["answers"]


def test_replay_json_and_file_output(tmp_path):
    report_path = tmp_path / "report.json"
    out_path = tmp_path / "stdout.json"
    assert replay.main(["--json", "--out", str(report_path)]) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["state_digest"]
    assert all(proof["verified"] for a in report["answers"] for proof in [a["now"]["proof"]])
    old_facts = {c["old_fact"] for c in report["changes"]}
    assert any("I live in Berlin" in f for f in old_facts)
    assert "I work at Acme" in old_facts
    # --out and --json carry the same report.
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        replay.main(["--json", "--out", str(out_path)])
    assert json.loads(buf.getvalue()) == report == json.loads(out_path.read_text(encoding="utf-8"))


def test_replay_runs_as_a_module_without_network():
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(ROOT),
        "http_proxy": "http://127.0.0.1:9",
        "https_proxy": "http://127.0.0.1:9",
        "NO_PROXY": "",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "infinitydb.replay"],
        check=False, capture_output=True, text=True, timeout=60, env=env, cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    assert "RESULT: PASS" in proc.stdout


def test_replay_console_script_declared():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'infinitydb-replay = "infinitydb.replay:main"' in pyproject
