"""One SQLite file per tenant, with the leak check a reviewer actually asks for.

The kill criterion this file implements: **a one-file-per-tenant mode with a
cross-tenant read test at 100k atoms on the SQLite path.** The two tenants in
:func:`test_100k_atoms_do_not_cross_a_tenant_boundary` share a root directory,
share a user id, and share nothing else.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from infinitydb import format as format_contract
from infinitydb.tenancy import (
    TenantDirectory,
    TenantError,
    TenantMismatchError,
    tenant_filename,
)

ATOMS_PER_TENANT = 50_000


def _seed(engine, user_id: str, token: str, count: int) -> None:
    """Bulk-write atoms and their turn windows, so recall has a real index.

    Bulk rather than ``add()`` on purpose: the point of this file is the file
    boundary at volume, not extraction. The rows are the same shape ``add()``
    writes, including the FTS-indexed window text.
    """
    atoms = [
        (
            f"L1_{token}{index:08d}",
            user_id,
            f"{token} ledger entry number {index} for the quarterly review",
            "fact",
            f"L0_{token}",
            0.9,
            1000.0 + index,
            1000.0 + index,
            None,
            1000.0 + index,
            "asserted",
        )
        for index in range(count)
    ]
    engine.conn.executemany(
        "INSERT INTO l1_atoms (id, user_id, fact, category, source_id, importance, "
        "access_count, ts, valid_from, valid_to, recorded_at, epistemic) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
        [(a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7], a[8], a[9], a[10]) for a in atoms],
    )
    windows = [
        (f"L1_{token}{index:08d}", user_id, "s1", index, f"{token} ledger entry {index}",
         f"{token} ledger entry {index} for the quarterly review", 1000.0 + index)
        for index in range(count)
    ]
    engine.conn.executemany(
        "INSERT INTO l1_turn_windows (atom_id, user_id, session_id, seq, turn_text, "
        "window_text, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
        windows,
    )
    engine.conn.commit()


def test_a_hostile_tenant_id_cannot_leave_the_root(tmp_path: Path) -> None:
    directory = TenantDirectory(tmp_path / "data")
    escape = directory.path_for("../../etc/passwd")
    assert escape.parent == (tmp_path / "data").resolve()
    assert ".." not in escape.name
    assert escape.name.endswith(".sqlite")


def test_two_ids_that_slug_the_same_get_different_files(tmp_path: Path) -> None:
    directory = TenantDirectory(tmp_path / "data")
    assert directory.path_for("Acme Corp") != directory.path_for("Acme-Corp")
    assert directory.path_for("Acme Corp") == directory.path_for("Acme Corp")


def test_a_created_file_describes_its_own_tenant(tmp_path: Path) -> None:
    directory = TenantDirectory(tmp_path / "data")
    engine = directory.open("acme")
    try:
        engine.add("I live in Bengaluru and my name is Ada.", user_id="ada",
                   ts=1_795_996_800.0)
    finally:
        engine.close()
    assert directory.tenants() == ["acme"]
    info = format_contract.read_format(directory.path_for("acme"))
    assert info["tenant_id"] == "acme"
    assert info["format_version"] == format_contract.FORMAT_VERSION
    # Without the stamp a copied file would be anonymous; with it, the file name
    # can be checked against the contents.
    assert directory.path_for("acme").name == tenant_filename("acme")


def test_a_file_copied_into_another_tenant_is_refused(tmp_path: Path) -> None:
    directory = TenantDirectory(tmp_path / "data")
    directory.open("acme").close()
    shutil.copy2(directory.path_for("acme"), directory.path_for("globex"))
    digest_before = directory.path_for("globex").read_bytes()
    with pytest.raises(TenantMismatchError) as raised:
        directory.open("globex")
    assert "acme" in str(raised.value)
    assert directory.path_for("globex").read_bytes() == digest_before


def test_bad_tenant_ids_are_refused(tmp_path: Path) -> None:
    directory = TenantDirectory(tmp_path / "data")
    for bad in ("", "   ", "a" * 200, "line\nbreak"):
        with pytest.raises(TenantError):
            directory.path_for(bad)


@pytest.mark.parametrize("atoms", [ATOMS_PER_TENANT])
def test_100k_atoms_do_not_cross_a_tenant_boundary(tmp_path: Path, atoms: int) -> None:
    directory = TenantDirectory(tmp_path / "data")
    acme = directory.open("acme")
    globex = directory.open("globex")
    try:
        _seed(acme, "shared-user", "acmezebra", atoms)
        _seed(globex, "shared-user", "globexwombat", atoms)
        total = directory.atom_count("acme") + directory.atom_count("globex")
        assert total == 2 * atoms, total

        # The same user id in both tenants: what separates them is the file. A
        # query built from the *other* tenant's vocabulary can still match on
        # the shared words, so the assertion is that no foreign fact and no
        # foreign id ever comes back — not that the result set is empty.
        intruder = acme.recall("globexwombat ledger entry", user_id="shared-user", n=10)
        assert all("globexwombat" not in row["fact"] for row in intruder["results"])
        assert all(not row["id"].startswith("L1_globexwombat") for row in intruder["results"])
        own = acme.recall("acmezebra ledger entry", user_id="shared-user", n=10)
        assert own["results"]
        assert all("acmezebra" in row["fact"] for row in own["results"])

        # And the ids themselves never appear in the other file.
        acme_ids = {row[0] for row in acme.conn.execute("SELECT id FROM l1_atoms LIMIT 200")}
        globex_ids = {row[0] for row in globex.conn.execute("SELECT id FROM l1_atoms LIMIT 200")}
        assert acme_ids and globex_ids
        assert not (acme_ids & globex_ids)
    finally:
        directory.close()

    report = directory.audit()
    assert report["ok"] is True, report["problems"]
    assert report["tenants"] == ["acme", "globex"]
    assert report["shared_atom_ids"] == {}
    assert sum(entry["atoms"] for entry in report["files"]) == 2 * atoms


def test_the_audit_names_a_planted_leak(tmp_path: Path) -> None:
    directory = TenantDirectory(tmp_path / "data")
    acme = directory.open("acme")
    try:
        _seed(acme, "shared-user", "acmezebra", 5)
    finally:
        acme.close()
    globex = directory.open("globex")
    try:
        _seed(globex, "shared-user", "globexwombat", 5)
        # Pre-condition: nothing has leaked yet, so the report below is reacting
        # to the row this test plants and not to the fixture.
        leaked = globex.conn.execute(
            "SELECT id FROM l1_atoms WHERE id LIKE 'L1_acmezebra%' LIMIT 1"
        ).fetchone()
        assert leaked is None
    finally:
        globex.close()

    # Copy one row across by hand — the operator error a per-file layout cannot
    # prevent, which is why the audit exists.
    source = sqlite3.connect(directory.path_for("acme"))
    row = source.execute(
        "SELECT id, user_id, fact, category, source_id, importance, ts, valid_from, "
        "recorded_at, epistemic FROM l1_atoms LIMIT 1"
    ).fetchone()
    source.close()
    target = sqlite3.connect(directory.path_for("globex"))
    target.execute(
        "INSERT INTO l1_atoms (id, user_id, fact, category, source_id, importance, "
        "access_count, ts, valid_from, valid_to, recorded_at, epistemic) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, ?, ?)",
        row,
    )
    target.commit()
    target.close()

    report = directory.audit()
    assert report["ok"] is False
    assert "acme|globex" in report["shared_atom_ids"]
    assert any("share" in problem for problem in report["problems"])


def test_an_unstamped_file_is_adopted_by_the_tenant_that_opens_it(tmp_path: Path) -> None:
    directory = TenantDirectory(tmp_path / "data")
    engine = directory.open("acme")
    engine.add("I live in Lisbon.", user_id="ada", ts=1_795_996_800.0)
    engine.close()
    # Strip the tenant stamp, the way a file from before this module would look.
    conn = sqlite3.connect(directory.path_for("acme"))
    conn.execute("DELETE FROM infinitydb_schema_meta WHERE key = 'tenant_id'")
    conn.commit()
    conn.close()

    assert directory.tenants()[0].startswith("unowned:")
    reopened = directory.open("acme")
    try:
        reopened.add("I live in Porto.", user_id="ada", ts=1_795_996_900.0)
    finally:
        reopened.close()
    assert directory.tenants() == ["acme"]
