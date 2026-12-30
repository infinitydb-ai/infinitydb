"""The `infinitydb` command: install, serve, status, doctor.

Four verbs, no daemon and no dependency beyond the standard library:

    infinitydb install --target all          # patch MCP host configs, with backups
    infinitydb serve --transport sse --port 8765
    infinitydb status --db memory.db
    infinitydb doctor                        # end-to-end self-check, exit 0 only if clean

`install` writes the *absolute* path of the interpreter that ran it, because a
host that spawns `python` from its own PATH finds a different virtualenv than
the one this package is installed in. Every config it touches is copied to a
timestamped ``.bak`` first, and unrelated keys in the file are preserved.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

SERVER_NAME = "infinitydb"
TARGETS = ("all", "cursor", "claude-code", "claude-desktop")
DEFAULT_SSE_URL = "http://127.0.0.1:8765/sse"


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------
def home_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """The user's home, overridable for tests (``--home`` or ``INFINITYDB_HOME``)."""
    if override:
        return Path(override)
    env = os.environ.get("INFINITYDB_HOME")
    return Path(env) if env else Path.home()


def claude_desktop_config(home: Path) -> Path:
    """The documented Claude Desktop config location for this OS."""
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def config_paths(home: Path, target: str = "all") -> list[Path]:
    """Every config file a target needs, in a stable order."""
    mapping = {
        "cursor": [home / ".cursor" / "mcp.json"],
        "claude-code": [home / ".claude.json"],
        "claude-desktop": [claude_desktop_config(home)],
    }
    if target == "all":
        paths: list[Path] = []
        for name in ("cursor", "claude-code", "claude-desktop"):
            paths.extend(mapping[name])
        return paths
    if target not in mapping:
        raise ValueError(f"unknown target {target!r}; choose from {', '.join(TARGETS)}")
    return list(mapping[target])


# --------------------------------------------------------------------------
# install
# --------------------------------------------------------------------------
def server_entry(
    transport: str = "stdio",
    *,
    sse_url: str = DEFAULT_SSE_URL,
    db_path: str | None = None,
) -> dict[str, Any]:
    """The `mcpServers` value for a host config."""
    if transport == "sse":
        return {"type": "sse", "url": sse_url}
    entry: dict[str, Any] = {
        "command": sys.executable,
        "args": ["-m", "infinitydb.mcp_server"],
    }
    if db_path:
        entry["env"] = {"INFINITYDB_PATH": os.path.abspath(db_path)}
    return entry


def patch_config(path: Path, entry: dict[str, Any], *, name: str = SERVER_NAME) -> dict[str, Any]:
    """Merge one server entry into a host's JSON config, with a backup."""
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: str | None = None
    existing: dict[str, Any] = {}
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup_path = path.with_name(f"{path.name}.bak.{stamp}")
        shutil.copy2(path, backup_path)
        backup = str(backup_path)
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            try:
                existing = json.loads(raw)
            except json.JSONDecodeError:
                # Keep the unusable original in the backup and start clean rather
                # than refusing to install because someone left a trailing comma.
                existing = {}
        if not isinstance(existing, dict):
            existing = {}
    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers[name] = entry
    existing["mcpServers"] = servers
    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return {"path": str(path), "backup": backup, "created": backup is None}


def install(
    target: str = "all",
    *,
    transport: str = "stdio",
    sse_url: str = DEFAULT_SSE_URL,
    db_path: str | None = None,
    home: str | os.PathLike[str] | None = None,
    out=print,
) -> list[dict[str, Any]]:
    """Patch every config for ``target``; returns one record per file."""
    if transport not in ("stdio", "sse"):
        raise ValueError("transport must be 'stdio' or 'sse'")
    entry = server_entry(transport, sse_url=sse_url, db_path=db_path)
    records = []
    for path in config_paths(home_dir(home), target):
        record = patch_config(path, entry)
        records.append(record)
        action = "created" if record["created"] else "patched"
        suffix = f" (backup {record['backup']})" if record["backup"] else ""
        out(f"{action}: {record['path']}{suffix}")
    out(f"server: {sys.executable} -m infinitydb.mcp_server  transport={transport}")
    return records


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------
def status(db_path: str, out=print) -> dict[str, Any]:
    """Counts a reader actually needs, plus whether the proof chain is intact."""
    from infinitydb.core.engine import InfinityDB
    from infinitydb.core.proof import verify_proof

    if not os.path.exists(db_path) and db_path != ":memory:":
        raise SystemExit(f"no database at {db_path}")
    db = InfinityDB(db_path)
    atom_counts = db.conn.execute(
        """
        SELECT
            SUM(CASE WHEN a.valid_to IS NULL THEN 1 ELSE 0 END) AS active,
            SUM(CASE WHEN a.valid_to IS NOT NULL THEN 1 ELSE 0 END) AS superseded
        FROM l1_atoms a
        """
    ).fetchone()
    active = int(atom_counts["active"] or 0)
    superseded = int(atom_counts["superseded"] or 0)
    archived = 0
    if db._store.backend_name == "sqlite":
        row = db.conn.execute(
            "SELECT count(*) FROM l1_consolidation WHERE archived = 1"
        ).fetchone()
        archived = int(row[0])
    edges = {row["relation"]: int(row["n"]) for row in db.conn.execute(
        "SELECT relation, count(*) AS n FROM l1_atom_relations GROUP BY relation"
    ).fetchall()}
    procedures = 0
    if db._store.backend_name == "sqlite":
        procedures = int(
            db.conn.execute("SELECT count(*) FROM l1_procedures").fetchone()[0]
        )
    proofs = db.conn.execute(
        """
        SELECT p.hash, p.source_log_id, p.char_start, p.char_end, a.fact, l.raw
        FROM l6_proof p
        JOIN l1_atoms a ON a.id = p.atom_id
        JOIN l0_logs l ON l.id = p.source_log_id
        """
    ).fetchall()
    verified = sum(
        1
        for row in proofs
        if verify_proof(
            row["hash"], row["fact"], row["source_log_id"], row["raw"],
            row["char_start"], row["char_end"],
        )
    )
    report = {
        "db": os.path.abspath(db_path) if db_path != ":memory:" else db_path,
        "atoms_active": active,
        "atoms_superseded": superseded,
        "atoms_archived": archived,
        "edges": edges,
        "procedures": procedures,
        "proofs_total": len(proofs),
        "proofs_verified": verified,
        "proof_chain_ok": verified == len(proofs),
    }
    out(f"database        {report['db']}")
    out(f"atoms           {active} active, {superseded} superseded, {archived} archived")
    edge_text = ", ".join(f"{k}={v}" for k, v in sorted(edges.items())) or "none"
    out(f"typed edges     {edge_text}")
    out(f"procedures      {procedures}")
    out(
        f"L6 proofs       {verified}/{len(proofs)} verified"
        + ("" if report["proof_chain_ok"] else "  ** chain broken **")
    )
    return report


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------
def doctor(db_path: str | None = None, out=print) -> int:
    """Run add → supersede → consolidate → recall → verify_proof end to end."""
    from infinitydb.core.engine import InfinityDB

    cleanup_dir: str | None = None
    path = db_path
    if path is None:
        cleanup_dir = tempfile.mkdtemp(prefix="infinitydb-doctor-")
        path = os.path.join(cleanup_dir, "doctor.db")

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        out(f"{'PASS' if ok else 'FAIL'}  {name}{'  ' + detail if detail else ''}")

    db = InfinityDB(path)
    try:
        log_old = db.add(
            "I live in Berlin and prefer dark mode.", user_id="doctor", session_id="doctor"
        )
        old = db.conn.execute(
            "SELECT id, ts FROM l1_atoms WHERE source_id = ?", (log_old,)
        ).fetchone()
        check("add", old is not None, f"{log_old}")

        log_new = db.add(
            "I moved to Lisbon.", user_id="doctor", session_id="doctor",
            auto_supersede=False,
        )
        new = db.conn.execute(
            "SELECT id FROM l1_atoms WHERE source_id = ?", (log_new,)
        ).fetchone()
        relation = db.supersede_fact(old["id"], new["id"], "doctor")
        interval = db.atom_interval(old["id"])
        check(
            "supersede_fact",
            bool(relation) and interval is not None and interval["valid_to"] is not None,
            f"valid_to={interval['valid_to']:.0f}" if interval and interval["valid_to"] else "",
        )

        report = db.consolidate(user_id="doctor", tau=0.05)
        check("consolidate", isinstance(report, dict) and "archived" in report,
              f"{report.get('active_atoms', 0)} atoms scanned")

        current = db.recall("where do I live", user_id="doctor", n=3)
        facts = " | ".join(item["fact"] for item in current["results"])
        check(
            "recall",
            bool(current["results"]) and "Lisbon" in facts,
            f"{len(current['results'])} memories",
        )

        proof = db.get_proof(old["id"])
        check(
            "verify_proof",
            bool(proof) and proof["verified"] is True,
            "superseded atom still verifies",
        )
    finally:
        db.conn.close()
        if cleanup_dir:
            shutil.rmtree(cleanup_dir, ignore_errors=True)

    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        out(f"doctor: {len(checks) - len(failed)}/{len(checks)} passed; failed: {', '.join(failed)}")
        return 1
    out(f"doctor: {len(checks)}/{len(checks)} passed")
    return 0


# --------------------------------------------------------------------------
# serve + argument parsing
# --------------------------------------------------------------------------
def check_file(path: str, out=print) -> int:
    """Say what a memory file is and whether this reader can still read it.

    This is the command a customer runs on an archive they found in a bucket: it
    answers "does the current release still open this, and whose file is it?"
    without opening the engine, so a newer-format file is reported rather than
    written to. Exit status is 0 only when the file opens.
    """
    from infinitydb import format as format_contract

    if not os.path.exists(path):
        out(f"no file at {path}")
        return 2
    try:
        info = format_contract.read_format(path)
    except format_contract.FormatError as exc:
        out(str(exc))
        return 1
    out(format_contract.describe(path))
    if info["legacy"]:
        out("legacy          yes (unstamped; adopted as v1 on the next write)")
    if info["writer"]:
        out(f"writer          {info['writer']}")
    return 0


def merge_command(
    source: str,
    target: str,
    *,
    user_id: str | None = None,
    dry_run: bool = False,
    out=print,
) -> int:
    """Copy one store's memory into another and verify the result."""
    from infinitydb.merge import merge, verify_merge

    report = merge(source, target, user_id=user_id, dry_run=dry_run)
    out(str(report))
    if dry_run:
        return 0
    result = verify_merge(source, target, merge_tag=report.merge_tag, user_id=user_id)
    out(
        f"verify          {result['atoms_checked']} atoms, "
        f"{result['proofs_checked']} proofs, "
        f"{len(result['proofs_failed'])} failed"
    )
    return 0 if result["ok"] else 1


def upgrade_command(
    source: str,
    target: str | None = None,
    *,
    dry_run: bool = False,
    in_place: bool = False,
    overwrite: bool = False,
    out=print,
) -> int:
    """Copy a memory file forward to the current format version, then verify it.

    This upgrades the *on-disk format* of a file. Bringing memory in from another
    product is ``infinitydb-migrate``, a different command for a different job.
    """
    from infinitydb.format_migrate import FormatUpgradeError, upgrade

    try:
        report = upgrade(
            source, target, dry_run=dry_run, in_place=in_place, overwrite=overwrite
        )
    except (FormatUpgradeError, FileExistsError, FileNotFoundError, ValueError) as exc:
        out(f"migrate failed: {exc}")
        return 1
    out(str(report))
    return 0 if report.ok else 1


def serve(
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: str | None = None,
) -> int:
    from infinitydb import mcp_server

    if db_path:
        mcp_server.DB_PATH = db_path
        mcp_server.db = mcp_server.open_db(db_path)
    if transport == "sse":
        mcp_server.run_sse(host, port)
        return 0
    mcp_server.run_stdio()
    return 0


def retain_command(
    db_path: str,
    policy_path: str,
    *,
    user_id: str | None = None,
    apply: bool = False,
    journal: bool = False,
    verify: bool = False,
    expect_plan: str | None = None,
) -> int:
    """Evaluate a retention policy, printing what it would do before doing it."""
    from infinitydb.core.engine import InfinityDB
    from infinitydb.core.policy import RetentionPolicyError, parse_rules

    try:
        payload = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"cannot read {policy_path}: {exc}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f"{policy_path} is not valid JSON: {exc}", file=sys.stderr)
        return 2
    try:
        rules = parse_rules(payload)
    except RetentionPolicyError as exc:
        print(f"policy rejected: {exc}", file=sys.stderr)
        return 2
    if not os.path.exists(db_path):
        print(f"no memory file at {db_path}", file=sys.stderr)
        return 2

    db = InfinityDB(db_path=db_path)
    try:
        if verify:
            check = db.verify_retention_journal(user_id=user_id)
            if check["verified"]:
                print(
                    f"journal: {check['entries']} entr(y/ies), chain verified, "
                    f"{check['scoped_entries']} in scope"
                )
            else:
                print(f"journal: FAILED — {check['reason']}")
            print(f"head   {check['head'] or '(empty)'}")
            print(
                f"{len(check['plans'])} plan(s), {len(check['policies'])} policy "
                "digest(s) recorded"
            )
            return 0 if check["verified"] else 1
        if journal:
            rows = db.retention_journal(user_id=user_id)
            if not rows:
                print("retention journal: empty")
            for row in rows:
                print(
                    f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(row['recorded_at']))}  "
                    f"{row['rule']:<24}  {row['category']:<14}  "
                    f"{row['fact_sha256'][:16]}  {row['atom_id']}"
                )
            return 0

        try:
            report = db.retain(
                rules,
                user_id=user_id,
                dry_run=not apply,
                expected_plan_hash=expect_plan,
            )
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    finally:
        db.close()

    mode = "APPLIED" if apply else "dry run"
    print(
        f"retention: {len(rules)} rule(s), {mode}, "
        f"{report['atoms_scanned']} atom(s) scanned"
    )
    for entry in report["rules"]:
        print(f"  {entry['action']:<6} {entry['name']:<26} {entry['selected']} atom(s)")
    print(
        f"selected {report['selected']}, protected {report['protected']}, "
        f"purged {report['purged']}"
    )
    for reason, count in sorted(report["skipped"].items()):
        print(f"  skipped {count}: {reason}")
    for item in report["sample"]:
        print(f"  - {item['category']:<14} {item['epistemic']:<9} {item['atom_id']}")
    print(f"policy {report['policy_digest']}")
    print(f"plan   {report['plan_hash']}")
    if not apply and report["selected"]:
        print(
            "nothing was written. approve this exact plan with:\n"
            f"  --apply --expect-plan {report['plan_hash']}"
        )
    if apply and report["purged"]:
        print(
            "journalled in l5_retention_log. this is a row delete, not "
            "crypto-shredding: an older backup still contains the rows."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="infinitydb",
        description="Install, run and check an InfinityDB memory server.",
    )
    parser.add_argument("--version", action="store_true", help="print the package version")

    sub = parser.add_subparsers(dest="command")

    install_cmd = sub.add_parser("install", help="patch MCP host configs")
    install_cmd.add_argument("--target", choices=TARGETS, default="all")
    install_cmd.add_argument("--transport", choices=("stdio", "sse"), default="stdio")
    install_cmd.add_argument("--sse-url", default=DEFAULT_SSE_URL)
    install_cmd.add_argument("--db", default=None)
    install_cmd.add_argument("--home", default=None, help="override the home directory")

    serve_cmd = sub.add_parser("serve", help="run the MCP server")
    serve_cmd.add_argument("--transport", choices=("stdio", "sse"), default="stdio")
    serve_cmd.add_argument("--host", default="127.0.0.1")
    serve_cmd.add_argument("--port", type=int, default=8765)
    serve_cmd.add_argument("--db", default=None)

    status_cmd = sub.add_parser("status", help="counts and proof-chain health")
    status_cmd.add_argument("--db", default=os.path.expanduser("~/.infinitydb/memory.db"))

    doctor_cmd = sub.add_parser("doctor", help="end-to-end self-check")
    doctor_cmd.add_argument("--db", default=None)

    replay_cmd = sub.add_parser(
        "replay", help="watch memory change, resolve a conflict and replay history"
    )
    replay_cmd.add_argument("--json", action="store_true", help="print the report as JSON")
    replay_cmd.add_argument("--out", default=None, help="write the report JSON to this path")

    check_cmd = sub.add_parser(
        "check", help="report a file's format version and tenant, read-only"
    )
    check_cmd.add_argument("path", help="the .sqlite memory file to inspect")

    merge_cmd = sub.add_parser(
        "merge", help="copy one store's memory into another and verify it"
    )
    merge_cmd.add_argument("source", help="the store to copy from (never modified)")
    merge_cmd.add_argument("--into", dest="target", required=True, help="the store to copy into")
    merge_cmd.add_argument("--user", default=None, help="only copy this user's memory")
    merge_cmd.add_argument("--dry-run", action="store_true", help="report without writing")

    upgrade_cmd = sub.add_parser(
        "upgrade",
        help="copy a memory file forward to the current format version, verifying it",
    )
    upgrade_cmd.add_argument("source")
    upgrade_cmd.add_argument("target", nargs="?", default=None)
    upgrade_cmd.add_argument("--dry-run", action="store_true")
    upgrade_cmd.add_argument("--in-place", action="store_true")
    upgrade_cmd.add_argument("--overwrite", action="store_true")

    retain_cmd = sub.add_parser(
        "retain",
        help="preview or apply a retention policy (L5 forgetting)",
    )
    retain_cmd.add_argument("policy", help="JSON policy file: {\"rules\": [...]}")
    retain_cmd.add_argument(
        "--db", default=os.path.expanduser("~/.infinitydb/memory.db"), help="memory file"
    )
    retain_cmd.add_argument("--user", default=None, help="only this user's atoms")
    retain_cmd.add_argument(
        "--apply", action="store_true", help="actually purge (default is a dry run)"
    )
    retain_cmd.add_argument(
        "--journal", action="store_true", help="print what earlier runs purged"
    )
    retain_cmd.add_argument(
        "--verify",
        action="store_true",
        help="re-walk the journal's hash chain and report the first break",
    )
    retain_cmd.add_argument(
        "--expect-plan",
        default=None,
        help="refuse to purge unless the plan hash matches the one you approved",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "version", False):
        from infinitydb import __version__

        print(__version__)
        return 0
    if args.command == "install":
        install(
            args.target,
            transport=args.transport,
            sse_url=args.sse_url,
            db_path=args.db,
            home=args.home,
        )
        return 0
    if args.command == "serve":
        return serve(args.transport, args.host, args.port, args.db)
    if args.command == "status":
        report = status(args.db)
        return 0 if report["proof_chain_ok"] else 1
    if args.command == "doctor":
        return doctor(args.db)
    if args.command == "replay":
        from infinitydb.replay import main as replay_main

        replay_argv = (["--json"] if args.json else []) + (
            ["--out", args.out] if args.out else []
        )
        return replay_main(replay_argv)
    if args.command == "check":
        return check_file(args.path)
    if args.command == "merge":
        return merge_command(
            args.source, args.target, user_id=args.user, dry_run=args.dry_run
        )
    if args.command == "upgrade":
        return upgrade_command(
            args.source,
            args.target,
            dry_run=args.dry_run,
            in_place=args.in_place,
            overwrite=args.overwrite,
        )
    if args.command == "retain":
        return retain_command(
            args.db,
            args.policy,
            user_id=args.user,
            apply=args.apply,
            journal=args.journal,
            verify=args.verify,
            expect_plan=args.expect_plan,
        )
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
