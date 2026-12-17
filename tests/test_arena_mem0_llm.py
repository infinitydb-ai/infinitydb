"""The mem0 infer=True row's arithmetic and its refusal, without a key or a call.

mem0's LLM write path is what its headline numbers come from, and it cannot run
on a free-tier endpoint: one extraction prompt is already larger than the whole
per-minute budget. These tests pin the measured constants, the preflight verdict
and the environment plumbing, so the blocker stays documented and the adapter
stays runnable the moment a paid ceiling exists.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "benchmarks"))

from arena.systems.mem0_llm_system import Mem0LLMSystem
from arena.systems.mem0_prompt_cost import (
    FREE_TIER_TPM,
    add_tokens,
    corpus_tokens,
    days_at,
    preflight,
    prompt_tokens,
)


def test_measured_prompt_constants_reproduce_the_observations():
    # Measured with a stubbed client: 35,247 / 35,669 / 37,060 chars.
    assert prompt_tokens(1) == pytest.approx(8811, abs=5)
    assert prompt_tokens(5) == pytest.approx(8918, abs=5)
    assert prompt_tokens(18) == pytest.approx(9265, abs=5)


def test_one_add_already_exceeds_a_free_tier_minute():
    assert add_tokens(1) == pytest.approx(9211, abs=5)
    assert add_tokens(1) > FREE_TIER_TPM


def test_corpus_bill_for_the_published_question_set():
    # 5,880 turns across the ten LoCoMo conversations, one add() per turn.
    total = corpus_tokens(5880)
    assert total / 1e6 == pytest.approx(54.2, abs=0.5)
    assert days_at(total, 200_000) == pytest.approx(271, abs=3)


def test_preflight_names_the_reason():
    blocked = preflight(419, tpm=8000, max_output=400)
    assert blocked["verdict"] == "blocked-tpm"
    assert blocked["prompt_tokens_per_add"] > blocked["tpm"]

    roomy = preflight(419, tpm=40_000, max_output=400)
    assert roomy["verdict"] == "runs"

    daily = preflight(419, tpm=40_000, max_output=400, tpd=200_000)
    assert daily["verdict"] == "blocked-tpd"
    assert daily["days_at_tpd"] == pytest.approx(19.3, abs=0.5)


def test_preflight_refuses_before_any_request(monkeypatch):
    monkeypatch.delenv("ARENA_MEM0_ALLOW_OVER_TPM", raising=False)
    system = Mem0LLMSystem("/tmp/arena-test", "conv-26", turns=419)
    with pytest.raises(SystemExit) as exc:
        system._preflight()
    message = str(exc.value)
    assert "413" in message and "9211" in message.replace(",", "")


def test_preflight_can_be_overridden_with_the_real_ceiling(monkeypatch):
    monkeypatch.setenv("ARENA_MEM0_TPM", "40000")
    system = Mem0LLMSystem("/tmp/arena-test", "conv-26", turns=419)
    system._preflight()  # must not raise

    monkeypatch.setenv("ARENA_MEM0_TPM", "8000")
    monkeypatch.setenv("ARENA_MEM0_ALLOW_OVER_TPM", "1")
    system._preflight()  # explicit override still allowed


def test_llm_config_is_environment_only(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "not-a-real-key")
    monkeypatch.setenv("ARENA_MEM0_LLM_MODEL", "openai/gpt-oss-120b")
    system = Mem0LLMSystem("/tmp/arena-test", "conv-26", turns=419)
    cfg = system._llm_config()
    assert cfg["provider"] == "openai"
    assert cfg["config"]["model"] == "openai/gpt-oss-120b"
    assert cfg["config"]["openai_base_url"] == "https://api.groq.com/openai/v1"
    assert cfg["config"]["api_key"] == "not-a-real-key"


def test_missing_key_is_named_not_echoed(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    system = Mem0LLMSystem("/tmp/arena-test", "conv-26", turns=419)
    with pytest.raises(SystemExit) as exc:
        system._llm_config()
    assert "GROQ_API_KEY" in str(exc.value)


def test_mem0_llm_is_the_inferring_twin_of_mem0():
    from arena.systems.mem0_system import Mem0System

    assert Mem0LLMSystem.INFER is True
    assert Mem0System.INFER is False
    assert Mem0LLMSystem.name == "mem0_llm"
    assert issubclass(Mem0LLMSystem, Mem0System)


def test_cost_report_is_per_add():
    system = Mem0LLMSystem("/tmp/arena-test", "conv-26", turns=419)
    assert system.cost() == {
        "llm_calls": 0,
        "prompt_tokens_estimated": 0,
        "tokens_per_add": None,
    }
    system.llm_calls, system.prompt_chars = 2, 70_000
    assert system.cost()["tokens_per_add"] == pytest.approx(8750.0)
