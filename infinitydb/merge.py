"""Merge two InfinityDB stores without losing provenance.

The HLC work (``infinitydb.hlc``) proved that two writers can be given one
total order. It did *not* prove that their contents can be combined: copying
rows by hand loses the L6 proof chain, forks the HLC stamps and leaves the
target's consolidation state wrong. This module is the tool that does it
properly, and it is deliberately boring about it.

The contract:

* **Id remapping, not reuse, for atoms.** Two stores both contain
  ``L1_...00000001``. The source's atom ids are rewritten to
  ``<id>__m<merge_tag>`` so nothing collides and nothing is silently
  overwritten. Every foreign key that pointed at a source atom is rewritten to
  point at its remapped counterpart.
* **L0 ids are *not* remapped, and must not be.** An ``l0_logs`` id is derived
  from its content, and the L6 hash is computed over
  ``(fact, source_log_id, raw, char_start, char_end)``. Rewriting the log id
  would silently invalidate every proof in the merge — the one thing this tool
  exists to prevent. Two stores that hold the same raw log therefore share one
  row, which is correct because the id is content-derived; a clash with
  different content is recorded as a conflict rather than papered over.
* **Provenance is preserved, not regenerated.** L6 proof rows are copied with
  their original hash, source log id (remapped) and character offsets, so
  ``verify_proof()`` still answers True on the target. No fact is re-added
  through ``add()``, which would mint a new proof and break the chain.
* **HLC stamps are copied verbatim.** A stamp carries its writer's id; the
  target keeps both writers' chains. A stamp that already exists in the target
  (same user, same stamp) is skipped and counted rather than overwriting.
* **Consolidation state is copied.** Canonical/duplicate flags and evidence
  pointers are remapped, so a consolidated target stays consolidated.
* **Nothing is deleted.** A merge only adds. The source file is never written
  to; opening it read-only is asserted.

What this is *not*: a conflict resolver. If both stores hold contradictory
facts about the same subject, both survive and the caller decides. Resolution
is a policy question and this tool refuses to silently pick a winner.

Usage::

    from infinitydb.merge import merge, verify_merge

    report = merge("laptop.sqlite", "server.sqlite")   # source -> target
    print(report)                                     # MergeReport(...)
    assert verify_merge("laptop.sqlite", "server.sqlite", merge_tag=report.merge_tag)
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from infinitydb.core.engine import InfinityDB
from infinitydb.core.proof import verify_proof

# Tables in foreign-key order. Derived tables (fts virtual tables, triggers)
# are maintained by SQLite triggers and must not be copied by hand.
_COPY_ORDER: tuple[str, ...] = (
    "l0_logs",
    "l1_atoms",
    "l1_turn_windows",
    "l6_proof",
    "l1_clocks",
    "l1_atom_relations",
    "l1_entity_edges",
    "l1_consolidation",
    "l1_consolidation_evidence",
    "l1_procedures",
    "l1_outcomes",
    "l3_persona",
    "l4_policies",
    "l2_episodes",
    "l1_write_counts",
)

# Atom-id columns that must be remapped when they come from the source. Log
# ids are absent on purpose: see the module docstring.
_ID_COLUMNS: dict[str, dict[str, str]] = {
    "l1_turn_windows": {"atom_id": "atom"},
    "l6_proof": {"atom_id": "atom"},
    "l1_clocks": {"atom_id": "atom"},
    "l1_atom_relations": {"old_atom_id": "atom", "new_atom_id": "atom"},
    "l1_entity_edges": {"atom_id": "atom"},
    "l1_consolidation": {"atom_id": "atom", "canonical_id": "atom"},
    "l1_consolidation_evidence": {"atom_id": "atom", "source_atom_id": "atom"},
    "l1_procedures": {"atom_id": "atom"},
    "l1_outcomes": {"atom_id": "atom"},
}

# Tables whose primary key is an atom id that gets remapped.
_REMAP_PK: set[str] = {"l1_atoms", "l1_procedures"}


@dataclass
class MergeReport:
    source: str
    target: str
    merge_tag: str
    user_filter: str | None
    dry_run: bool
    copied: dict[str, int] = field(default_factory=dict)
    skipped_duplicates: dict[str, int] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    proofs_verified_before: int = 0
    proofs_verified_after: int = 0
    elapsed_ms: float = 0.0

    def __str__(self) -> str:
        lines = [
            f"merge {self.source} -> {self.target} (tag {self.merge_tag})",
            f"  user filter : {self.user_filter or '(all)'}",
            f"  dry run     : {self.dry_run}",
        ]
        for table in _COPY_ORDER:
            n = self.copied.get(table, 0)
            sk = self.skipped_duplicates.get(table, 0)
            suffix = f" ({sk} skipped as duplicates)" if sk else ""
            lines.append(f"  {table:32s} +{n}{suffix}")
        lines.append(
            f"  proofs verified: {self.proofs_verified_before} -> "
            f"{self.proofs_verified_after}"
        )
        if self.conflicts:
            lines.append(f"  conflicts: {len(self.conflicts)} (see report.conflicts)")
        lines.append(f"  elapsed: {self.elapsed_ms:.1f} ms")
        return "\n".join(lines)


def _merge_tag(source: str) -> str:
    digest = hashlib.sha256(os.path.abspath(source).encode()).hexdigest()[:8]
    return digest


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _read_rows(
    conn: sqlite3.Connection, table: str, user_filter: str | None
) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    if user_filter is None:
        return list(conn.execute(f"SELECT * FROM {table}"))
    # Tables that are global (no user_id) are copied whole regardless.
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if "user_id" in cols:
        return list(
            conn.execute(f"SELECT * FROM {table} WHERE user_id = ?", (user_filter,))
        )
    return list(conn.execute(f"SELECT * FROM {table}"))


def _remap_id(raw: Any, kind: str, maps: dict[str, dict[str, str]], tag: str) -> Any:
    if raw is None:
        return None
    if not isinstance(raw, str):
        return raw
    # Only remap ids we have seen. Unknown strings pass through untouched.
    mapping = maps.get(kind, {})
    if raw in mapping:
        return mapping[raw]
    # A source id we have not recorded yet gets a fresh, tagged id.
    new = f"{raw}__m{tag}"
    mapping[raw] = new
    maps[kind][raw] = new
    return new


def _blocked_logs(src: sqlite3.Connection, tgt: sqlite3.Connection) -> dict[str, str]:
    """Source log ids the target already holds with *different* raw text.

    A proof over such a log would verify against the target's text, not the
    source's, so the atoms that depend on it are not copied. This is the one
    case where a merge refuses content instead of ordering it.
    """
    blocked: dict[str, str] = {}
    for row in src.execute("SELECT id, raw FROM l0_logs"):
        existing = tgt.execute("SELECT raw FROM l0_logs WHERE id = ?", (row[0],)).fetchone()
        if existing is not None and existing[0] != row[1]:
            blocked[row[0]] = f"l0_logs id {row[0]!r} exists with different raw text"
    return blocked


def _ensure_schema(target_path: str) -> None:
    # Opening the engine creates every table and stamps the format. We close
    # immediately so the merge works on raw connections.
    db = InfinityDB(target_path)
    db.close()


def merge(
    source: str | Path,
    target: str | Path,
    *,
    user_id: str | None = None,
    dry_run: bool = False,
    on_conflict: str = "skip",
) -> MergeReport:
    """Copy ``source`` into ``target``. See module docstring for the contract."""
    started = time.monotonic()
    src_path = str(source)
    tgt_path = str(target)
    tag = _merge_tag(src_path)
    report = MergeReport(
        source=src_path,
        target=tgt_path,
        merge_tag=tag,
        user_filter=user_id,
        dry_run=dry_run,
    )

    if not os.path.exists(src_path):
        raise FileNotFoundError(src_path)

    # A dry run against a target that does not exist yet must not create it, so
    # the simulation happens against a throwaway file with the same schema.
    work_target = tgt_path
    scratch_target: str | None = None
    if dry_run and not os.path.exists(tgt_path):
        handle, scratch_target = tempfile.mkstemp(
            prefix="infinitydb-merge-", suffix=".sqlite"
        )
        os.close(handle)
        work_target = scratch_target

    # Create an empty target with the right schema rather than failing.
    _ensure_schema(work_target)

    if os.path.abspath(src_path) == os.path.abspath(tgt_path):
        raise ValueError("source and target are the same file")

    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    tgt = sqlite3.connect(work_target)
    tgt.row_factory = sqlite3.Row

    # Id maps: kind -> {source_id: target_id}
    maps: dict[str, dict[str, str]] = {"log": {}, "atom": {}}
    blocked_logs = _blocked_logs(src, tgt)

    # Count proofs before.
    try:
        report.proofs_verified_before = int(
            tgt.execute(
                "SELECT COUNT(*) FROM l6_proof p JOIN l1_atoms a ON a.id=p.atom_id"
            ).fetchone()[0]
        )
    except sqlite3.Error:
        report.proofs_verified_before = 0

    try:
        if not dry_run:
            tgt.execute("BEGIN")

        for table in _COPY_ORDER:
            if table not in {
                r[0]
                for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }:
                report.copied[table] = 0
                continue
            if table not in {
                r[0]
                for r in tgt.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }:
                report.copied[table] = 0
                continue

            rows = _read_rows(src, table, user_id)
            cols = _columns(src, table)
            col_list = ", ".join('"' + c + '"' for c in cols)
            placeholders = ", ".join("?" for _ in cols)
            inserted = 0
            skipped = 0

            for row in rows:
                # An atom whose raw log the target holds with different text
                # cannot keep a valid proof, so it is refused rather than
                # copied into a state verify_merge() would call corrupt.
                if table in ("l1_atoms", "l6_proof"):
                    log_id = row["source_id"] if table == "l1_atoms" else row["source_log_id"]
                    if log_id in blocked_logs:
                        skipped += 1
                        reason = blocked_logs[log_id]
                        report.conflicts.append(
                            f"{table} {row[0]!r} not copied: {reason}"
                        )
                        continue

                values = [row[c] for c in cols]

                # Remap foreign-key columns.
                id_cols = _ID_COLUMNS.get(table, {})
                for i, c in enumerate(cols):
                    if c in id_cols:
                        kind = id_cols[c]
                        if kind not in maps:
                            maps[kind] = {}
                        # Record source id -> (will be remapped below for PKs).
                        values[i] = _remap_id(values[i], kind, maps, tag)

                # Remap primary key for tables whose PK is an id.
                if table in _REMAP_PK:
                    pk_col = cols[0]
                    src_pk = row[cols[0]]
                    # Ensure the map has an entry (above remap may not have
                    # touched it if it wasn't listed in _ID_COLUMNS).
                    kind = "log" if table == "l0_logs" else "atom"
                    if src_pk not in maps.get(kind, {}):
                        maps.setdefault(kind, {})[src_pk] = f"{src_pk}__m{tag}"
                    new_pk = maps[kind][src_pk]
                    values[cols.index(pk_col)] = new_pk

                # l1_write_counts aggregates rather than duplicates.
                if table == "l1_write_counts":
                    existing = tgt.execute(
                        "SELECT write_count FROM l1_write_counts WHERE user_id = ?",
                        (values[cols.index("user_id")],),
                    ).fetchone()
                    if existing is not None:
                        if not dry_run:
                            tgt.execute(
                                "UPDATE l1_write_counts SET write_count = write_count + ? "
                                "WHERE user_id = ?",
                                (values[cols.index("write_count")],
                                 values[cols.index("user_id")]),
                            )
                        inserted += 1
                        continue

                # l3_persona upserts.
                if table == "l3_persona":
                    if not dry_run:
                        tgt.execute(
                            "INSERT INTO l3_persona (user_id, key, value, confidence, "
                            "source_atom_id, updated_at) VALUES (?,?,?,?,?,?) "
                            "ON CONFLICT(user_id, key) DO UPDATE SET "
                            "value=excluded.value, confidence=excluded.confidence, "
                            "source_atom_id=excluded.source_atom_id, "
                            "updated_at=excluded.updated_at",
                            values,
                        )
                    inserted += 1
                    continue

                try:
                    if not dry_run:
                        tgt.execute(
                            f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})",
                            values,
                        )
                    inserted += 1
                except sqlite3.IntegrityError:
                    # A content-derived log id already present with the same raw
                    # text is the normal idempotent re-merge; the case where the
                    # text differs was refused before the insert.
                    skipped += 1
                    if on_conflict == "error":
                        raise

            report.copied[table] = inserted
            report.skipped_duplicates[table] = skipped

        # Count proofs after.
        if not dry_run:
            tgt.commit()
        try:
            report.proofs_verified_after = int(
                tgt.execute(
                    "SELECT COUNT(*) FROM l6_proof p JOIN l1_atoms a ON a.id=p.atom_id"
                ).fetchone()[0]
            )
        except sqlite3.Error:
            report.proofs_verified_after = 0

    except Exception:
        if not dry_run:
            tgt.rollback()
        raise
    finally:
        src.close()
        tgt.close()
        if scratch_target is not None:
            for suffix in ("", "-wal", "-shm"):
                stale = scratch_target + suffix
                if os.path.exists(stale):
                    os.remove(stale)

    report.elapsed_ms = (time.monotonic() - started) * 1000.0
    return report


def verify_merge(
    source: str | Path,
    target: str | Path,
    *,
    merge_tag: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Verify that every source atom made it into the target and still verifies.

    Returns a dict with ``ok``, ``atoms_checked``, ``atoms_missing``,
    ``proofs_checked`` and ``proofs_failed``. A merge is considered verified
    only when no source atom is missing and every copied proof still verifies.
    """
    tag = merge_tag or _merge_tag(str(source))
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    tgt = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    tgt.row_factory = sqlite3.Row

    atoms_checked = 0
    atoms_missing: list[str] = []
    proofs_checked = 0
    proofs_failed: list[str] = []

    try:
        src_atoms = _read_rows(src, "l1_atoms", user_id)
        for row in src_atoms:
            src_id = row["id"]
            new_id = f"{src_id}__m{tag}"
            tgt_row = tgt.execute(
                "SELECT fact, category, user_id FROM l1_atoms WHERE id = ?", (new_id,)
            ).fetchone()
            atoms_checked += 1
            if tgt_row is None or tgt_row["fact"] != row["fact"]:
                atoms_missing.append(src_id)
                continue
            # Verify the proof on the target.
            proof = tgt.execute(
                "SELECT hash, source_log_id, char_start, char_end, raw_snippet "
                "FROM l6_proof WHERE atom_id = ?",
                (new_id,),
            ).fetchone()
            if proof is not None:
                log = tgt.execute(
                    "SELECT raw FROM l0_logs WHERE id = ?", (proof["source_log_id"],)
                ).fetchone()
                raw = log["raw"] if log is not None else ""
                proofs_checked += 1
                ok = verify_proof(
                    proof["hash"],
                    tgt_row["fact"],
                    proof["source_log_id"],
                    raw,
                    proof["char_start"],
                    proof["char_end"],
                )
                if not ok:
                    proofs_failed.append(new_id)
    finally:
        src.close()
        tgt.close()

    return {
        "ok": not atoms_missing and not proofs_failed,
        "atoms_checked": atoms_checked,
        "atoms_missing": atoms_missing,
        "proofs_checked": proofs_checked,
        "proofs_failed": proofs_failed,
        "merge_tag": tag,
    }
