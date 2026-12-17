"""The on-disk format contract: a version number inside the file, and a reader that refuses a newer one.

The ten-year claim this module exists to make is not "fast retrieval". It is
**a file written today still opens**. That claim is cheap to state and easy to
break silently, because nothing in SQLite stops a v3 writer from adding a column
a v1 reader has never heard of, and nothing stops a v1 reader from opening a
file it will then corrupt.

So the contract is written where it cannot drift from the data:

* ``infinitydb_schema_meta['format_version']`` holds an integer. A file without
  the key is a **legacy** file (written before this module existed), which is by
  definition the v1 layout, and is stamped on first write by this reader.
* Every open calls :func:`guard` *before* any DDL. A file whose version is
  **greater** than :data:`FORMAT_VERSION` is refused with an actionable error
  instead of being silently modified by an older reader.
* ``tests/test_format_contract.py`` holds a golden v1 fixture
  (``tests/fixtures/format/v1.sqlite``) and must keep opening it forever. Bumping
  :data:`FORMAT_VERSION` does not let a future release delete that test: the rule
  is that a v1 file keeps working, not that the current version works.

What is deliberately *not* here: a migration framework. A format bump is a
promise to keep reading the old shape, which is a code change and a fixture, not
a flag to flip.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

#: The format this build writes. Bump only with a new golden fixture and a
#: reader for every earlier version.
FORMAT_VERSION = 1

#: First version that ever existed, and the shape a file without a stamp has.
LEGACY_VERSION = 1

META_TABLE = "infinitydb_schema_meta"
VERSION_KEY = "format_version"
CREATED_KEY = "format_created_at"
WRITER_KEY = "format_writer"
TENANT_KEY = "tenant_id"


class FormatError(RuntimeError):
    """The file is not an InfinityDB file, or is damaged in a way we can name."""


class FutureFormatError(FormatError):
    """The file was written by a newer InfinityDB than this reader.

    Raised *before* any write. The message names both versions, because the
    caller's next action (upgrade, or copy the data out with the newer tool)
    depends on knowing which side is behind.
    """

    def __init__(self, path: str, file_version: int, reader_version: int) -> None:
        super().__init__(
            f"{path} was written in InfinityDB format v{file_version}, but this "
            f"reader understands v{reader_version}. Upgrade InfinityDB "
            f"(pip install -U infinitydb-ai) or open the file with the newer "
            f"release; this reader refuses to modify it."
        )
        self.path = path
        self.file_version = file_version
        self.reader_version = reader_version


def open_readonly(path: str | Path, *, immutable: bool | None = None) -> sqlite3.Connection:
    """Open a database file for inspection, without modifying the database.

    The subtlety this function exists for: a plain ``mode=ro`` open of a WAL-mode
    database still creates the empty ``-wal``/``-shm`` sidecars, so *inspecting* a
    file would leave two files next to it; but ``immutable=1`` refuses to look at
    a ``-wal`` at all, so it reads a **stale** view of a database that a live
    process is still writing to.

    So the mode is decided by the file, not by the caller:

    * no ``-wal`` next to the database, or an empty one (the normal state of a
      closed file: a checkpoint folds the log into the database and resets it)
      — open ``immutable=1``, which locks nothing, writes nothing and creates
      nothing. Reading a v1 fixture or a support copy leaves zero trace.
    * a ``-wal`` that still holds frames (the database is open, or a process
      died before checkpointing) — open ``mode=ro``, which is the only way to
      see committed-but-uncheckpointed data, and may create the empty sidecars
      SQLite needs to read it.

    Pass ``immutable`` explicitly only in a test that is proving one of those two
    behaviours. Never use the returned connection as a live query path.
    """
    target = Path(path)
    if not target.exists():
        raise FormatError(f"{target} does not exist")
    if immutable is None:
        wal = target.with_name(target.name + "-wal")
        immutable = not (wal.exists() and wal.stat().st_size > 0)
    params = "mode=ro&immutable=1" if immutable else "mode=ro"
    conn = sqlite3.connect(f"{target.resolve().as_uri()}?{params}", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def read_format(path: str | Path) -> dict[str, Any]:
    """Read the format stamp from a file without opening it for writing.

    Returns a dict with ``format_version`` (``None`` when the file predates the
    stamp), ``legacy``, ``created_at``, ``writer``, ``tenant_id`` and
    ``tables``. Raises :class:`FormatError` when the file is not SQLite or holds
    no InfinityDB tables at all.
    """
    try:
        conn = open_readonly(path)
    except sqlite3.DatabaseError as exc:
        # A file that is not a database raises here, not in the schema probe.
        raise FormatError(f"{path} is not a SQLite database ({exc})") from exc
    try:
        try:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        except sqlite3.DatabaseError as exc:
            raise FormatError(
                f"{path} is not readable as SQLite ({exc})"
            ) from exc
        if not tables:
            raise FormatError(f"{path} is empty: no tables, so not an InfinityDB file")
        if META_TABLE not in tables:
            if "l1_atoms" not in tables:
                raise FormatError(
                    f"{path} has tables but none of them are InfinityDB memory "
                    f"({sorted(tables)[:5]}…) — refusing to treat it as one"
                )
            return {
                "format_version": None,
                "legacy": True,
                "created_at": None,
                "writer": None,
                "tenant_id": None,
                "tables": len(tables),
                "path": str(path),
            }
        meta = {
            row["key"]: row["value"]
            for row in conn.execute(f"SELECT key, value FROM {META_TABLE}")
        }
    finally:
        conn.close()

    raw_version = meta.get(VERSION_KEY)
    if raw_version is None:
        # A file with the meta table but no stamp was written by a build between
        # the two features; it is the v1 layout with no version number recorded.
        version: int | None = None
        legacy = True
    else:
        try:
            version = int(raw_version)
        except (TypeError, ValueError) as exc:
            raise FormatError(
                f"{path} has a non-integer format_version {raw_version!r}"
            ) from exc
        legacy = False
    created = meta.get(CREATED_KEY)
    return {
        "format_version": version,
        "legacy": legacy,
        "created_at": float(created) if created else None,
        "writer": meta.get(WRITER_KEY),
        "tenant_id": meta.get(TENANT_KEY),
        "tables": len(tables),
        "path": str(path),
    }


def guard(conn: sqlite3.Connection, *, path: str = ":memory:") -> dict[str, Any]:
    """Check the format stamp on an open connection; raise if it is too new.

    Called by the engine immediately after the connection is opened and before
    any DDL, so an old reader cannot add tables to a newer file.
    """
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (META_TABLE,),
    ).fetchone()
    if row is None:
        return {"format_version": None, "legacy": True, "path": path}
    stamp = conn.execute(
        f"SELECT value FROM {META_TABLE} WHERE key = ?", (VERSION_KEY,)
    ).fetchone()
    if stamp is None:
        return {"format_version": None, "legacy": True, "path": path}
    try:
        file_version = int(stamp[0])
    except (TypeError, ValueError) as exc:
        raise FormatError(
            f"{path} has a non-integer format_version {stamp[0]!r}"
        ) from exc
    if file_version > FORMAT_VERSION:
        raise FutureFormatError(path, file_version, FORMAT_VERSION)
    return {"format_version": file_version, "legacy": False, "path": path}


def stamp(
    conn: sqlite3.Connection,
    *,
    created_at: float | None = None,
    writer: str | None = None,
    tenant_id: str | None = None,
) -> None:
    """Record this reader's format version once, and never rewrite it.

    A reopen must not move ``format_created_at``: the question "when was this
    file created" is answered by the file, not by the last process that touched
    it. Per-key ``INSERT OR IGNORE`` keeps that true for every field.
    """
    now = time.time() if created_at is None else float(created_at)
    entries = [(VERSION_KEY, str(FORMAT_VERSION)), (CREATED_KEY, repr(now))]
    if writer is not None:
        entries.append((WRITER_KEY, writer))
    if tenant_id is not None:
        entries.append((TENANT_KEY, tenant_id))
    conn.executemany(
        f"INSERT OR IGNORE INTO {META_TABLE}(key, value) VALUES (?, ?)", entries
    )


def describe(path: str | Path) -> str:
    """One human-readable line, for a CLI or a support ticket."""
    info = read_format(path)
    version = info["format_version"]
    label = "legacy (pre-stamp)" if info["legacy"] else f"v{version}"
    created = info["created_at"]
    when = (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created))
        if created
        else "unknown"
    )
    tenant = info["tenant_id"] or "-"
    return (
        f"{info['path']}: format {label} (reader v{FORMAT_VERSION}), "
        f"created {when}, tenant {tenant}, {info['tables']} tables"
    )
