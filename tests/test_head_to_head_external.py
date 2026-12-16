"""Tests for the external sqlite-vec + FTS5 baseline in the head-to-head harness."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("sqlite_vec")

HARNESS = Path(__file__).resolve().parents[1] / "benchmarks" / "rust_head_to_head.py"


def _harness():
    spec = importlib.util.spec_from_file_location("rust_head_to_head", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sqlite_vec_baseline_isolates_tenants_and_returns_results(tmp_path):
    harness = _harness()
    api = harness._SqliteVecFTSAPI(str(tmp_path / "ext.sqlite"))
    try:
        for tenant, text in (
            ("tenant-a", "Customer: refund policy needs a manual review in Madrid"),
            ("tenant-a", "Customer: invoice approval was approved by the finance team"),
            ("tenant-b", "Customer: refund policy is blocked on a missing document"),
        ):
            api.write(text, tenant, "s1", harness.embed([text])[0])

        lexical = api.search_lexical("refund policy review", "tenant-a", 5)
        assert api.result_count(lexical) == 1
        hybrid = api.search_hybrid("refund policy review", "tenant-a", 5)
        assert 1 <= api.result_count(hybrid) <= 5
        # A query for a missing tenant must never return another tenant's rows.
        isolated = api.search_hybrid("refund policy", "tenant-other", 5)
        assert api.result_count(isolated) == 0
        assert api.result_count(api.search_lexical("refund policy", "tenant-other", 5)) == 0
        assert api.prepare_hybrid() is None

        stats = api.stats()
        assert stats["engine_kind"] == "external library stack, not a memory product"
        assert stats["sqlite_vec_version"].startswith("v")
        assert stats["max_ram_mb"] is None
    finally:
        api.close()


def test_match_expression_drops_punctuation_and_quotes_tokens():
    harness = _harness()
    assert harness._SqliteVecFTSAPI._match_expression("Refund, policy! (review)") == (
        '"refund" OR "policy" OR "review"'
    )
    assert harness._SqliteVecFTSAPI._match_expression("  ...  ") == ""
