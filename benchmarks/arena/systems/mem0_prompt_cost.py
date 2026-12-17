"""Measured token cost of mem0's LLM write path, and the arithmetic that gates it.

mem0 2.2.1 with ``infer=True`` sends one extraction prompt per ``add()`` call.
That prompt is almost entirely static: mem0's extraction instructions plus its
worked examples. Measured 2026-12-01 with a stubbed OpenAI client, so no tokens
were spent and no completion could perturb the count — ``json.dumps(messages)``
in the request body was:

    one turn        35,247 chars  ~= 8,811 tokens
    five turns      35,669 chars  ~= 8,917 tokens
    eighteen turns  37,060 chars  ~= 9,265 tokens

which is a fixed ~8,784-token instruction block plus ~26.7 tokens per turn of
conversation. Token counts are characters/4, so treat them as +-10%; the ceiling
they are compared against (8,000) is far below the fixed block either way.

That fixed block is why this row cannot be produced on a free-tier key. Every
Groq free-tier chat model this account can reach advertises
``x-ratelimit-limit-tokens: 8000`` (``allam-2-7b``: 6000, and its 7k context
cannot hold the prompt at all), so one ``add()`` exceeds the per-minute ceiling
before a single completion token is requested. The API enforces it per request,
not as a budget — the run returns ``413 Request too large ... on tokens per
minute (TPM): Limit 8000, Requested 8031``.

At ~9.2k tokens per add the whole 10-conversation, 5,880-turn corpus costs
~54M tokens: ~270 days at 200k tokens/day even if the per-request ceiling were
raised. So the honest published state of this row is *blocked, with the reason
measured* — not "unmeasured", and not a number from a different mode.
"""
from __future__ import annotations

BASE_PROMPT_TOKENS = 8784.0
TOKENS_PER_TURN = 26.7
FREE_TIER_TPM = 8000
DEFAULT_MAX_OUTPUT = 400
FREE_TIER_TPD = 200_000


def prompt_tokens(turns_in_add: int = 1) -> float:
    """Static instruction block plus the conversation turns in this ``add()``."""
    return BASE_PROMPT_TOKENS + TOKENS_PER_TURN * max(1, int(turns_in_add))


def add_tokens(turns_in_add: int = 1, max_output: int = DEFAULT_MAX_OUTPUT) -> float:
    """What one ``add()`` costs against a per-minute token ceiling."""
    return prompt_tokens(turns_in_add) + max_output


def corpus_tokens(turn_count: int, max_output: int = DEFAULT_MAX_OUTPUT) -> float:
    """Cost of ingesting ``turn_count`` turns one turn per ``add()``."""
    return float(turn_count) * add_tokens(1, max_output)


def days_at(tokens: float, daily: int) -> float:
    return tokens / float(daily) if daily else float("inf")


def preflight(
    turn_count: int,
    tpm: int = FREE_TIER_TPM,
    max_output: int = DEFAULT_MAX_OUTPUT,
    tpd: int | None = None,
) -> dict:
    """Decide, before the first request, whether this key can run the row at all.

    ``tpm`` is the per-minute token ceiling the endpoint actually advertises
    (``ARENA_MEM0_TPM``); ``tpd`` the daily budget when one is known.
    """
    per_add = add_tokens(1, max_output)
    total = corpus_tokens(turn_count, max_output)
    fits_tpm = per_add <= tpm
    if not fits_tpm:
        verdict = "blocked-tpm"
    elif tpd is not None and total > tpd:
        verdict = "blocked-tpd"
    else:
        verdict = "runs"
    return {
        "verdict": verdict,
        "turns": int(turn_count),
        "prompt_tokens_per_add": prompt_tokens(1),
        "tokens_per_add": per_add,
        "tpm": tpm,
        "tokens_for_corpus": total,
        "tpd": tpd,
        "days_at_tpd": days_at(total, tpd) if tpd else None,
    }
