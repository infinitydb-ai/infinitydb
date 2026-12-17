"""Backend selection, fallback and wheel tag tests that need no Rust build."""

from __future__ import annotations

import importlib.util
import warnings
import zipfile
from pathlib import Path

import pytest

from infinitydb import InfinityDB


def test_default_backend_is_legacy_python():
    db = InfinityDB(":memory:")
    try:
        assert db.backend == "python"
    finally:
        db.close()


def test_invalid_backend_is_rejected():
    with pytest.raises(ValueError):
        InfinityDB(":memory:", backend="sqlite")


def test_rust_backend_falls_back_to_python_with_warning(monkeypatch, tmp_path):
    from infinitydb.core import rust_backend

    monkeypatch.setattr(rust_backend, "engine_library_available", lambda: False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        db = InfinityDB(tmp_path / "fallback.db", backend="rust")
    try:
        assert isinstance(db, InfinityDB)
        assert db.backend == "python"
        assert any("falling back to the legacy Python engine" in str(w.message) for w in caught)
    finally:
        db.close()


def test_rust_backend_rejects_postgres_dsn():
    with pytest.raises(ValueError):
        InfinityDB(":memory:", dsn="postgresql://localhost/x", backend="rust")


def _load_wheel_script():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "build_wheel.py"
    spec = importlib.util.spec_from_file_location("infinitydb_build_wheel", script_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_wheel_platform_tags():
    build_wheel = _load_wheel_script()
    assert build_wheel.wheel_platform_tag("linux-x86_64", "linux") == "linux_x86_64"
    assert build_wheel.wheel_platform_tag("linux-aarch64", "linux") == "linux_aarch64"
    assert build_wheel.wheel_platform_tag("macosx-11.0-arm64", "darwin") == "macosx_11_0_arm64"
    assert build_wheel.wheel_platform_tag("win-amd64", "win32") == "win_amd64"
    assert build_wheel.native_library_name("linux") == "libinfinity_engine.so"
    assert build_wheel.native_library_name("darwin") == "libinfinity_engine.dylib"
    assert build_wheel.native_library_name("win32") == "infinity_engine.dll"


def test_build_wheel_accepts_platform_tag_and_lib_path(tmp_path):
    build_wheel = _load_wheel_script()
    lib_name = build_wheel.native_library_name()
    library = tmp_path / lib_name
    library.write_bytes(b"not a real library")
    wheel = build_wheel.build_wheel(
        tmp_path / "dist",
        run_cargo=False,
        platform_tag="manylinux_2_28_x86_64",
        library=library,
    )
    assert wheel.name.endswith("-py3-none-manylinux_2_28_x86_64.whl")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert f"infinitydb/_native/{lib_name}" in names
        wheel_meta = archive.read(next(n for n in names if n.endswith(".dist-info/WHEEL")))
        assert "Tag: py3-none-manylinux_2_28_x86_64" in wheel_meta.decode("utf-8")
        entry_points = archive.read(
            next(n for n in names if n.endswith(".dist-info/entry_points.txt"))
        ).decode("utf-8")
        assert entry_points.startswith("[console_scripts]\n")
        assert "infinitydb = infinitydb.cli:main\n" in entry_points


def test_library_discovery_checks_bundled_native_dir():
    from infinitydb.rust_engine import _candidate_libraries

    candidates = list(_candidate_libraries())
    package = Path(__file__).resolve().parent.parent / "infinitydb" / "_native"
    assert any(candidate.parent == package for candidate in candidates)
