"""Step 3: the `infinitydb` command — install, status, doctor.

Config patching is tested against a temporary home, never the developer's real
``~/.cursor`` or ``~/.claude.json``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from infinitydb import InfinityDB
from infinitydb.cli import (
    claude_desktop_config,
    config_paths,
    doctor,
    install,
    main,
    patch_config,
    status,
)


def _sink(*_args, **_kwargs) -> None:
    return None


def test_install_patches_every_target_and_preserves_unrelated_keys(tmp_path):
    home = tmp_path / "home"
    cursor = home / ".cursor" / "mcp.json"
    cursor.parent.mkdir(parents=True)
    cursor.write_text(
        json.dumps({"theme": "dark", "mcpServers": {"other": {"command": "other"}}}),
        encoding="utf-8",
    )

    records = install("all", home=home, out=_sink)
    assert len(records) == 3
    assert {Path(record["path"]).name for record in records} == {
        "mcp.json",
        ".claude.json",
        "claude_desktop_config.json",
    }

    patched = json.loads(cursor.read_text(encoding="utf-8"))
    assert patched["theme"] == "dark"
    assert set(patched["mcpServers"]) == {"other", "infinitydb"}
    entry = patched["mcpServers"]["infinitydb"]
    assert entry["command"] == sys.executable
    assert entry["args"] == ["-m", "infinitydb.mcp_server"]

    backup = records[0]["backup"]
    assert backup is not None and Path(backup).exists()
    original = json.loads(Path(backup).read_text(encoding="utf-8"))
    assert "infinitydb" not in original["mcpServers"]

    # Re-installing overwrites the entry rather than duplicating it, and backs up
    # the file it is about to change.
    again = install("cursor", home=home, out=_sink)
    assert again[0]["backup"] is not None
    assert len(json.loads(cursor.read_text())["mcpServers"]) == 2


def test_install_writes_an_sse_entry_pointing_at_the_url(tmp_path):
    home = tmp_path / "home"
    install(
        "cursor",
        transport="sse",
        sse_url="http://127.0.0.1:9999/sse",
        home=home,
        out=_sink,
    )
    data = json.loads((home / ".cursor" / "mcp.json").read_text())
    assert data["mcpServers"]["infinitydb"] == {
        "type": "sse",
        "url": "http://127.0.0.1:9999/sse",
    }


def test_install_recovers_from_an_unparseable_config(tmp_path):
    home = tmp_path / "home"
    broken = home / ".claude.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{not json,", encoding="utf-8")

    records = install("claude-code", home=home, out=_sink)
    assert records[0]["backup"] is not None
    assert Path(records[0]["backup"]).read_text(encoding="utf-8") == "{not json,"
    assert "infinitydb" in json.loads(broken.read_text())["mcpServers"]


def test_config_paths_are_platform_correct(tmp_path):
    home = tmp_path
    assert config_paths(home, "cursor") == [home / ".cursor" / "mcp.json"]
    assert config_paths(home, "claude-code") == [home / ".claude.json"]
    assert claude_desktop_config(home).name == "claude_desktop_config.json"
    assert len(config_paths(home, "all")) == 3


def test_patch_config_creates_missing_directories(tmp_path):
    target = tmp_path / "a" / "b" / "mcp.json"
    record = patch_config(target, {"command": "x"})
    assert record["created"] is True
    assert record["backup"] is None
    assert json.loads(target.read_text())["mcpServers"]["infinitydb"] == {"command": "x"}


def test_doctor_passes_on_a_fresh_install_and_reports_each_step(capsys):
    assert doctor() == 0
    out = capsys.readouterr().out
    for step in ("add", "supersede_fact", "consolidate", "recall", "verify_proof"):
        assert f"PASS  {step}" in out
    assert "doctor: 5/5 passed" in out


def test_status_reports_counts_and_proof_health(tmp_path, capsys):
    path = tmp_path / "status.db"
    db = InfinityDB(str(path))
    old_log = db.add("I live in Berlin.", user_id="status", auto_supersede=False)
    new_log = db.add("I moved to Lisbon.", user_id="status", auto_supersede=False)
    atoms = {
        row["source_id"]: row["id"]
        for row in db.conn.execute("SELECT id, source_id FROM l1_atoms")
    }
    db.supersede_fact(atoms[old_log], atoms[new_log], "status")
    db.link_facts(atoms[new_log], atoms[old_log], "caused_by", user_id="status")
    db.add_procedure("deploy the worker", ["build", "ship"], user_id="status")
    db.conn.close()

    report = status(str(path))
    assert report["atoms_superseded"] == 1
    assert report["atoms_active"] >= 2
    assert report["edges"].get("caused_by") == 1
    assert report["procedures"] == 1
    assert report["proofs_total"] == report["proofs_verified"]
    assert report["proof_chain_ok"] is True
    printed = capsys.readouterr().out
    assert "typed edges" in printed and "caused_by=1" in printed


def test_main_dispatches_install_and_reports_usage(tmp_path, capsys):
    home = tmp_path / "home"
    assert main(["install", "--target", "cursor", "--home", str(home)]) == 0
    assert (home / ".cursor" / "mcp.json").exists()
    assert main([]) == 2  # no subcommand: help, non-zero
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip()


def test_check_reads_the_v1_fixture_read_only(capsys):
    fixture = Path(__file__).parent / "fixtures" / "format" / "v1.sqlite"
    before = fixture.read_bytes()
    assert main(["check", str(fixture)]) == 0
    out = capsys.readouterr().out
    assert "format v1 (reader v1)" in out
    # The whole point of the command: inspecting an archive changes nothing,
    # including the directory it sits in.
    assert fixture.read_bytes() == before
    assert sorted(p.name for p in fixture.parent.iterdir()) == ["v1.sqlite"]


def test_check_refuses_a_file_that_is_not_a_memory(tmp_path, capsys):
    assert main(["check", str(tmp_path / "missing.sqlite")]) == 2
    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"not a database")
    assert main(["check", str(junk)]) == 1


def test_merge_copies_one_store_into_another_and_verifies(tmp_path, capsys):
    source = tmp_path / "laptop.sqlite"
    target = tmp_path / "server.sqlite"
    db = InfinityDB(str(source))
    db.add("I maintain the payment service at Harrow Labs", user_id="ada")
    db.close()
    db = InfinityDB(str(target))
    db.add("I review every design doc on Thursdays", user_id="ada")
    db.close()

    assert main(["merge", str(source), "--into", str(target)]) == 0
    out = capsys.readouterr().out
    assert "proofs" in out and "failed" in out
    assert "0 failed" in out

    # Both facts are now in the target; the source is untouched.
    db = InfinityDB(str(target))
    try:
        facts = {row[0] for row in db.conn.execute("SELECT fact FROM l1_atoms")}
    finally:
        db.close()
    assert len(facts) == 2


def test_upgrade_copies_a_legacy_file_to_the_current_format(tmp_path, capsys):
    import sqlite3

    legacy = tmp_path / "legacy.sqlite"
    db = InfinityDB(str(legacy))
    db.add("I live in Bengaluru", user_id="ada")
    db.close()
    conn = sqlite3.connect(legacy)
    conn.execute("DELETE FROM infinitydb_schema_meta WHERE key = 'format_version'")
    conn.commit()
    conn.close()

    out_path = tmp_path / "v1.sqlite"
    assert main(["upgrade", str(legacy), str(out_path)]) == 0
    out = capsys.readouterr().out
    assert "legacy -> v1" in out
    assert "0 failed" in out
    assert out_path.exists()

    # A legacy file dropped by a reader of the wrong vintage is a non-zero exit,
    # not a traceback.
    newer = tmp_path / "newer.sqlite"
    conn = sqlite3.connect(out_path)
    conn.execute(
        "UPDATE infinitydb_schema_meta SET value = '99' WHERE key = 'format_version'"
    )
    conn.commit()
    conn.close()
    assert main(["upgrade", str(out_path), str(newer)]) == 1
    assert "cannot upgrade it downwards" in capsys.readouterr().out
