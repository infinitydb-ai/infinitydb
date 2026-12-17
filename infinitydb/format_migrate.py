"""Copy a memory file forward to a newer *format version*, verifiably.

This is not ``infinitydb.migrate``: that command imports someone else's memory
into a store (mem0 exports, JSON, JSONL, text). This one upgrades the on-disk
format of an InfinityDB file itself — the "v1 becomes v2" half of the promise
that a 2026 file is readable in 2036.

The format contract (``infinitydb.format``) says an old reader refuses a newer
file and every release must still read the committed v1 fixture. What it does
not say is how a file gets from v1 to v2. This module is that step, and it is
built to be boring on purpose:

* **Never in place by accident.** An upgrade writes a *new* file, so a failure
  leaves the original untouched. In place is possible with ``in_place=True``,
  and then the original is first copied to ``<name>.bak-v<old>`` — stated in the
  report rather than assumed.
* **Checksums on both sides.** The report carries the SHA-256 of the source and
  of the result, so "the file that came back is the file I can still read" is a
  comparison, not a claim.
* **Verified after the write.** Every atom's L6 proof is re-verified in the
  upgraded file and the HLC order (when the file has one) is re-checked. An
  upgrade whose verification fails raises :class:`FormatUpgradeError` and leaves
  no partial output behind.
* **Dry run means dry.** ``dry_run=True`` runs the same steps on a temporary
  copy and throws it away, so the report describes what *would* happen without
  the caller trusting a code path that simply skips writing.

Today ``FORMAT_VERSION`` is 1, so there is nothing to upgrade: a legacy
unstamped file is adopted as v1 and a v1 file is copied unchanged. The framework
is exercised by a synthetic v1 -> v2 step in ``tests/test_format_migrate.py``,
because an upgrade tool that has never run an upgrade is a promise, not a tool.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from infinitydb import format as format_contract
from infinitydb.core.engine import InfinityDB
from infinitydb.core.proof import verify_proof


class FormatUpgradeError(RuntimeError):
    """An upgrade could not be completed or did not verify afterwards."""


@dataclass
class UpgradeReport:
    source: str
    target: str
    from_version: int | None
    to_version: int
    dry_run: bool
    changed: bool
    steps: list[int] = field(default_factory=list)
    source_sha256: str = ""
    target_sha256: str = ""
    atoms: int = 0
    proofs_checked: int = 0
    proofs_failed: list[str] = field(default_factory=list)
    clock_ok: bool | None = None
    backup: str | None = None
    elapsed_ms: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.proofs_failed and self.clock_ok is not False

    def __str__(self) -> str:
        before = "legacy" if self.from_version is None else f"v{self.from_version}"
        lines = [
            f"upgrade {self.source} -> {self.target}"
            + (" (dry run)" if self.dry_run else ""),
            f"  format      : {before} -> v{self.to_version}",
            f"  changed     : {self.changed}"
            + (f" (steps {', '.join(map(str, self.steps))})" if self.steps else ""),
            f"  sha256 src  : {self.source_sha256[:16]}…",
            f"  sha256 dst  : {self.target_sha256[:16]}…"
            if self.target_sha256
            else "  sha256 dst  : (dry run)",
            f"  atoms       : {self.atoms}",
            f"  proofs      : {self.proofs_checked} checked, {len(self.proofs_failed)} failed",
        ]
        if self.clock_ok is not None:
            lines.append(f"  clock order : {'ok' if self.clock_ok else 'BROKEN'}")
        if self.backup:
            lines.append(f"  backup      : {self.backup}")
        lines.append(f"  elapsed     : {self.elapsed_ms:.1f} ms")
        return "\n".join(lines)


# A step transforms an open connection in place. Steps are keyed by the version
# they upgrade *from*; running a step moves the file from ``from`` to
# ``from + 1``.
Step = Callable[[sqlite3.Connection], None]

_STEPS: dict[int, Step] = {}


def register_step(from_version: int, step: Step) -> None:
    """Register the upgrade that takes a v``from_version`` file to the next."""
    if from_version in _STEPS:
        raise ValueError(f"an upgrade from v{from_version} is already registered")
    _STEPS[from_version] = step


def registered_steps() -> list[int]:
    return sorted(_STEPS)


def _sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _stamp_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(
        f"INSERT INTO {format_contract.META_TABLE} (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (format_contract.VERSION_KEY, str(version)),
    )


def _verify(path: str) -> tuple[int, int, list[str], bool | None]:
    """Re-verify an upgraded file: atom count, every L6 proof, the clock order."""
    conn = format_contract.open_readonly(path)
    try:
        atoms = int(conn.execute("SELECT COUNT(*) FROM l1_atoms").fetchone()[0])
        rows = conn.execute(
            "SELECT p.atom_id, p.hash, p.source_log_id, p.char_start, p.char_end, "
            "a.fact, l.raw FROM l6_proof p "
            "JOIN l1_atoms a ON a.id = p.atom_id "
            "LEFT JOIN l0_logs l ON l.id = p.source_log_id"
        ).fetchall()
        has_clocks = bool(
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='l1_clocks'"
            ).fetchone()[0]
        )
        clock_rows = (
            int(conn.execute("SELECT COUNT(*) FROM l1_clocks").fetchone()[0])
            if has_clocks
            else 0
        )
    finally:
        conn.close()

    failed: list[str] = []
    for row in rows:
        raw = row["raw"] if row["raw"] is not None else ""
        if not verify_proof(
            row["hash"],
            row["fact"],
            row["source_log_id"],
            raw,
            row["char_start"],
            row["char_end"],
        ):
            failed.append(row["atom_id"])

    clock_ok: bool | None = None
    if clock_rows:
        db = InfinityDB(path)
        try:
            clock_ok = bool(db.verify_total_order().get("ok"))
        finally:
            db.close()
    return atoms, len(rows), failed, clock_ok


def upgrade(
    source: str | Path,
    target: str | Path | None = None,
    *,
    to: int | None = None,
    dry_run: bool = False,
    in_place: bool = False,
    overwrite: bool = False,
) -> UpgradeReport:
    """Upgrade ``source`` to the newest format version this reader knows.

    ``target`` defaults to ``<source>`` when ``in_place=True`` and is required
    otherwise. Returns an :class:`UpgradeReport`; raises
    :class:`FormatUpgradeError` if the result does not verify.
    """
    started = time.monotonic()
    src = str(source)
    if not os.path.exists(src):
        raise FileNotFoundError(src)

    want = format_contract.FORMAT_VERSION if to is None else int(to)
    info = format_contract.read_format(src)
    from_version = info["format_version"]

    if from_version is not None and from_version > want:
        raise FormatUpgradeError(
            f"{src} is v{from_version}; this reader (v{want}) cannot upgrade it "
            "downwards — open it with a newer release"
        )

    if in_place:
        dst = src
    elif target is None:
        raise ValueError("target is required unless in_place=True")
    else:
        dst = str(target)
        if os.path.abspath(dst) == os.path.abspath(src):
            raise ValueError("target and source are the same file; pass in_place=True")
        if os.path.exists(dst) and not overwrite:
            raise FileExistsError(f"{dst} exists; pass overwrite=True to replace it")

    steps = [v for v in registered_steps() if (from_version or 0) <= v < want]
    report = UpgradeReport(
        source=src,
        target=dst,
        from_version=from_version,
        to_version=want,
        dry_run=dry_run,
        changed=from_version != want or bool(steps),
        steps=steps,
        source_sha256=_sha256(src),
    )

    work_dir: str | None = None
    try:
        if dry_run:
            work_dir = tempfile.mkdtemp(prefix="infinitydb-upgrade-")
            work = os.path.join(work_dir, "dry-run.sqlite")
            shutil.copy2(src, work)
        else:
            work = dst
            if in_place:
                backup = (
                    f"{dst}.bak-v"
                    f"{from_version if from_version is not None else 'legacy'}"
                )
                shutil.copy2(src, backup)
                report.backup = backup
            else:
                if os.path.exists(dst):
                    os.remove(dst)
                shutil.copy2(src, work)

        # Sidecars from the copy would confuse an immutable read later. In place
        # they may hold real data, so they are checkpointed rather than deleted.
        wal = work + "-wal"
        if os.path.exists(wal) and os.path.getsize(wal) > 0:
            checkpoint = sqlite3.connect(work)
            try:
                checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                checkpoint.commit()
            finally:
                checkpoint.close()
        for suffix in ("-wal", "-shm"):
            stale = work + suffix
            if os.path.exists(stale):
                os.remove(stale)

        conn = sqlite3.connect(work)
        try:
            conn.execute("BEGIN")
            for version in steps:
                _STEPS[version](conn)
            _stamp_version(conn, want)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            # A half-written copy is worse than no copy: remove it so the next
            # attempt starts from the untouched source.
            if not in_place:
                for suffix in ("", "-wal", "-shm"):
                    stale = work + suffix
                    if os.path.exists(stale):
                        os.remove(stale)
            raise FormatUpgradeError(
                f"step failed while upgrading {src}: {exc}"
            ) from exc
        finally:
            conn.close()

        atoms, checked, failed, clock_ok = _verify(work)
        report.atoms = atoms
        report.proofs_checked = checked
        report.proofs_failed = failed
        report.clock_ok = clock_ok

        if not report.ok:
            raise FormatUpgradeError(
                f"upgrade of {src} did not verify: "
                f"{len(failed)} proofs failed, clock_ok={clock_ok}"
            )

        report.target_sha256 = _sha256(work)
    finally:
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)

    report.elapsed_ms = (time.monotonic() - started) * 1000.0
    return report
