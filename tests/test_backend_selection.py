"""Backend selection, fallback and wheel tag tests that need no Rust build."""

from __future__ import annotations

import importlib.util
import warnings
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


def test_library_discovery_checks_bundled_native_dir():
    from infinitydb.rust_engine import _candidate_libraries

    candidates = list(_candidate_libraries())
    package = Path(__file__).resolve().parent.parent / "infinitydb" / "_native"
    assert any(candidate.parent == package for candidate in candidates)
