"""One SQLite file per tenant: the multi-tenant story on the default backend.

The published isolation claim — schema-per-tenant, zero cross-tenant reads at
100k atoms — was measured on PostgreSQL. The default install is SQLite, and
until this module existed the only multi-tenant option there was *one shared
file with no row-level security*, which is a weaker thing to say in a security
review than the PostgreSQL result suggests.

:class:`TenantDirectory` closes that gap the way the repository's other bets are
built: by removing the shared resource rather than by filtering it. Each tenant
gets its own SQLite file, so a cross-tenant read is not "blocked by a WHERE
clause" — there is no other tenant's row in the file to read.

Three properties it enforces, each testable:

1. **Containment.** The path is ``<slug>-<sha256[:10]>.sqlite``, so a tenant id
   of ``../../etc/passwd`` cannot leave the root, and two ids that slug down to
   the same text still get different files.
2. **Self-description.** The tenant id is stamped into the file's own format
   metadata (:mod:`infinitydb.format`), so a copied file still knows whose it is
   and :meth:`TenantDirectory.tenants` needs no external registry to disagree
   with.
3. **Refusal.** Opening a file that belongs to a different tenant raises before
   the engine is constructed, so a mismatched path never gets its schema touched.

Documented limit, because it matters: per-file separation removes the *read*
path leak, not the *operator* error of copying the wrong file. :meth:`audit`
exists so that error is detectable rather than assumed away.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import format as format_contract

_SLUG_RE = re.compile(r"[^a-z0-9]+")
MAX_TENANT_ID = 128


class TenantError(ValueError):
    """A tenant id, path or file that cannot be trusted."""


class TenantMismatchError(TenantError):
    """The file holds a different tenant's memory than the one requested."""


def _check_tenant_id(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise TenantError("tenant id must be a non-empty string")
    if len(tenant_id) > MAX_TENANT_ID:
        raise TenantError(f"tenant id must be at most {MAX_TENANT_ID} characters")
    if any(ord(ch) < 32 for ch in tenant_id):
        raise TenantError("tenant id must not contain control characters")
    return tenant_id


def tenant_filename(tenant_id: str, *, prefix: str = "tenant-", extension: str = ".sqlite") -> str:
    """Deterministic, filesystem-safe, collision-resistant file name for a tenant."""
    _check_tenant_id(tenant_id)
    digest = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:10]
    slug = _SLUG_RE.sub("-", tenant_id.lower()).strip("-")[:32] or "t"
    return f"{prefix}{slug}-{digest}{extension}"


class TenantDirectory:
    """A directory of one-file-per-tenant SQLite stores.

    ``open()`` returns a live :class:`infinitydb.InfinityDB` bound to that
    tenant's file; closing the directory closes every engine it handed out.

    The directory does not cache engines: two ``open("acme")`` calls return two
    independent connections to the same file, which is the same contract a
    process with two workers has. SQLite's write serialisation is what keeps the
    file consistent, exactly as it does for any two processes.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        prefix: str = "tenant-",
        extension: str = ".sqlite",
        create: bool = True,
    ) -> None:
        self.root = Path(root)
        self.prefix = prefix
        self.extension = extension
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        elif not self.root.is_dir():
            raise TenantError(f"{self.root} is not a directory")
        self._engines: list[Any] = []

    # -- paths -------------------------------------------------------------

    def path_for(self, tenant_id: str) -> Path:
        """Where a tenant's file lives. Pure function of the id and the root."""
        return self.root / tenant_filename(
            tenant_id, prefix=self.prefix, extension=self.extension
        )

    def exists(self, tenant_id: str) -> bool:
        return self.path_for(tenant_id).is_file()

    def files(self) -> list[Path]:
        return sorted(self.root.glob(f"{self.prefix}*{self.extension}"))

    def tenants(self) -> list[str]:
        """Every tenant id stamped in the directory's files, sorted.

        A file with no tenant stamp is reported as its own file name prefixed
        with ``unowned:`` rather than being silently skipped — an unstamped file
        in a tenant directory is an operational fact, not noise.
        """
        found: list[str] = []
        for path in self.files():
            try:
                info = format_contract.read_format(path)
            except format_contract.FormatError:
                found.append(f"unowned:{path.name}")
                continue
            found.append(info["tenant_id"] or f"unowned:{path.name}")
        return sorted(found)

    # -- engines -----------------------------------------------------------

    def open(self, tenant_id: str, **engine_kwargs: Any) -> Any:
        """Open (or create) one tenant's engine.

        Refuses a file stamped for another tenant *before* constructing the
        engine, so the wrong file is never written to.
        """
        _check_tenant_id(tenant_id)
        path = self.path_for(tenant_id)
        if path.is_file():
            info = format_contract.read_format(path)
            owner = info["tenant_id"]
            if owner is not None and owner != tenant_id:
                raise TenantMismatchError(
                    f"{path} belongs to tenant {owner!r}, not {tenant_id!r}"
                )
            if owner is None:
                stamp_conn = sqlite3.connect(path)
                try:
                    format_contract.stamp(stamp_conn, tenant_id=tenant_id)
                    stamp_conn.commit()
                finally:
                    stamp_conn.close()

        from .core.engine import InfinityDB

        engine = InfinityDB(str(path), **engine_kwargs)
        if not path.is_file():  # pragma: no cover - engine always creates it
            raise TenantError(f"engine did not create {path}")
        info = format_contract.read_format(path)
        if info["tenant_id"] is None:
            format_contract.stamp(engine.conn, tenant_id=tenant_id)
            engine.conn.commit()
        elif info["tenant_id"] != tenant_id:
            engine.close()
            raise TenantMismatchError(
                f"{path} belongs to tenant {info['tenant_id']!r}, not {tenant_id!r}"
            )
        self._engines.append(engine)
        return engine

    def atom_count(self, tenant_id: str) -> int:
        """Atoms in one tenant's file, read without opening the engine."""
        path = self.path_for(tenant_id)
        if not path.is_file():
            return 0
        conn = format_contract.open_readonly(path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM l1_atoms").fetchone()[0])
        finally:
            conn.close()

    def close(self) -> None:
        for engine in self._engines:
            # Closing twice is not an error the caller should have to handle, and
            # an engine that fails to close must not stop the others closing.
            with contextlib.suppress(Exception):
                engine.close()
        self._engines.clear()

    def __enter__(self) -> TenantDirectory:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- the check a security reviewer asks for ----------------------------

    def audit(self) -> dict[str, Any]:
        """Read every file in the directory and report what it can prove.

        Returns per-file format facts, and the answer to the one question a
        reviewer actually asks: *is any atom id present in two tenants' files?*
        Overlap is the fingerprint of a copy-paste leak; the report names the
        ids rather than only counting them.
        """
        per_file: list[dict[str, Any]] = []
        ids_by_tenant: dict[str, set[str]] = {}
        problems: list[str] = []
        for path in self.files():
            entry: dict[str, Any] = {"file": path.name}
            try:
                info = format_contract.read_format(path)
            except format_contract.FormatError as exc:
                entry["error"] = str(exc)
                problems.append(f"{path.name}: {exc}")
                per_file.append(entry)
                continue
            tenant = info["tenant_id"]
            entry.update(
                {
                    "tenant": tenant,
                    "format_version": info["format_version"],
                    "legacy": info["legacy"],
                    "created_at": info["created_at"],
                }
            )
            if tenant is None:
                problems.append(f"{path.name}: no tenant stamp")
            expected = tenant_filename(
                tenant, prefix=self.prefix, extension=self.extension
            ) if tenant else None
            if expected is not None and expected != path.name:
                problems.append(
                    f"{path.name}: stamped for {tenant!r}, which should be {expected}"
                )
            ids: set[str] = set()
            try:
                conn = format_contract.open_readonly(path)
                try:
                    ids = {
                        row[0]
                        for row in conn.execute("SELECT id FROM l1_atoms")
                    }
                finally:
                    conn.close()
            except sqlite3.Error as exc:  # pragma: no cover - corrupt file
                problems.append(f"{path.name}: {exc}")
            entry["atoms"] = len(ids)
            if tenant is not None:
                ids_by_tenant.setdefault(tenant, set()).update(ids)
            per_file.append(entry)

        overlap: dict[str, list[str]] = {}
        names = sorted(ids_by_tenant)
        for i, left in enumerate(names):
            for right in names[i + 1 :]:
                shared = ids_by_tenant[left] & ids_by_tenant[right]
                if shared:
                    overlap[f"{left}|{right}"] = sorted(shared)[:20]
                    problems.append(
                        f"{left} and {right} share {len(shared)} atom id(s)"
                    )

        return {
            "root": str(self.root),
            "tenants": names,
            "files": per_file,
            "shared_atom_ids": overlap,
            "problems": problems,
            "ok": not problems,
        }
