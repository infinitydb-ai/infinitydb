"""mem0 with its LLM write path on (``infer=True``), against an OpenAI-compatible endpoint.

This is the adapter the published tables say is missing: ``mem0`` in the arena
runs ``infer=False``, which is mem0 *without* a language model, while mem0's own
headline numbers come from the mode where a model extracts facts at write time.
Same dataset, same scoring, same per-turn ingestion as the ``mem0`` row — the
only difference is that each ``add()`` now calls the model.

Configuration is environment-only, because the key must not appear in a command
line or a results file::

    ARENA_MEM0_LLM_MODEL     openai/gpt-oss-20b                (default)
    ARENA_MEM0_LLM_BASE_URL  https://api.groq.com/openai/v1    (default)
    ARENA_MEM0_LLM_KEY_ENV   GROQ_API_KEY                      (default)
    ARENA_MEM0_TPM           per-minute token ceiling, 8000    (default)
    ARENA_MEM0_MAX_TOKENS    completion budget, 400            (default)
    ARENA_MEM0_ALLOW_OVER_TPM=1  attempt even when one add() cannot fit

The preflight is the point of this file. ``mem0_prompt_cost`` measured mem0's
extraction prompt at ~8,811 tokens for a single turn, so on a free-tier key
(8,000 TPM) every request would be rejected with an HTTP 413 — 419 identical
failures per conversation, no row. The adapter therefore states the arithmetic
and stops, unless the caller says it knows better.
"""
from __future__ import annotations

import json
import os

from .mem0_prompt_cost import DEFAULT_MAX_OUTPUT, FREE_TIER_TPM, preflight
from .mem0_system import Mem0System


class Mem0LLMSystem(Mem0System):
    name = "mem0_llm"
    INFER = True

    def __init__(self, workdir: str, conversation_id: str, **options) -> None:
        super().__init__(workdir, conversation_id, **options)
        self.llm_calls = 0
        self.prompt_chars = 0

    # -- configuration ---------------------------------------------------
    def _llm_config(self) -> dict:
        model = os.environ.get("ARENA_MEM0_LLM_MODEL", "openai/gpt-oss-20b")
        base_url = os.environ.get(
            "ARENA_MEM0_LLM_BASE_URL", "https://api.groq.com/openai/v1"
        )
        key_env = os.environ.get("ARENA_MEM0_LLM_KEY_ENV", "GROQ_API_KEY")
        api_key = os.environ.get(key_env)
        if not api_key:
            raise SystemExit(
                f"{key_env} is not set: mem0's infer=True path needs a model key. "
                "Export it from your secret store; do not paste it into a command."
            )
        return {
            "provider": "openai",
            "config": {
                "model": model,
                "api_key": api_key,
                "openai_base_url": base_url,
                "temperature": 0,
                "max_tokens": int(
                    os.environ.get("ARENA_MEM0_MAX_TOKENS", str(DEFAULT_MAX_OUTPUT))
                ),
            },
        }

    def _preflight(self) -> None:
        turns = int(self.options.get("turns") or 0)
        tpm = int(os.environ.get("ARENA_MEM0_TPM", str(FREE_TIER_TPM)))
        max_out = int(os.environ.get("ARENA_MEM0_MAX_TOKENS", str(DEFAULT_MAX_OUTPUT)))
        report = preflight(turns, tpm=tpm, max_output=max_out)
        if report["verdict"] != "blocked-tpm":
            return
        if os.environ.get("ARENA_MEM0_ALLOW_OVER_TPM") == "1":
            return
        raise SystemExit(
            "mem0 infer=True cannot run against this endpoint, and this is a "
            "measurement rather than a guess:\n"
            f"  mem0's extraction prompt alone is {report['prompt_tokens_per_add']:.0f} "
            f"tokens for one turn (measured, stubbed client)\n"
            f"  one add() with output is {report['tokens_per_add']:.0f} tokens\n"
            f"  this endpoint's per-minute ceiling is {report['tpm']} tokens\n"
            f"  the corpus ({report['turns']} turns here) needs "
            f"{report['tokens_for_corpus'] / 1e6:.1f}M tokens, one add() per turn\n"
            "So every request would be rejected with HTTP 413 before any output. "
            "Options: set ARENA_MEM0_TPM to the real ceiling of a paid tier, or "
            "ARENA_MEM0_ALLOW_OVER_TPM=1 to attempt it and record the failures."
        )

    # -- lifecycle -------------------------------------------------------
    def _reset(self) -> None:
        self._preflight()
        super()._reset()
        create = self.memory.llm.client.chat.completions.create

        def counted(**kwargs):
            # Count what was actually put on the wire, not what was intended.
            self.prompt_chars += len(
                json.dumps(kwargs.get("messages", []), ensure_ascii=False)
            )
            self.llm_calls += 1
            return create(**kwargs)

        self.memory.llm.client.chat.completions.create = counted

    def cost(self) -> dict:
        """Reported by ``worker.py`` as an ``llm_cost`` row after ingestion."""
        return {
            "llm_calls": self.llm_calls,
            "prompt_tokens_estimated": round(self.prompt_chars / 4.0),
            "tokens_per_add": round(self.prompt_chars / 4.0 / self.llm_calls, 1)
            if self.llm_calls
            else None,
        }
