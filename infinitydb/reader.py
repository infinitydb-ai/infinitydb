"""Answer a question from recalled memory, using any OpenAI-compatible chat endpoint.

The engine ships retrieval, not generation. ``qa_f1`` is zero in every
committed run because no reader model was available on the host. This module
is the reader side of that path: it takes the context ``recall()`` produced
and asks a model for an answer, so a deployment that *does* have a model can
measure answer accuracy instead of only retrieval quality.

Everything here uses ``urllib`` from the standard library, so the core engine
keeps zero third-party dependencies. A reader call is the only thing that
leaves the machine, and only when a caller passes one in.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

__all__ = [
    "chat_reader",
    "ollama_reader",
    "openai_reader",
    "render_context",
]


_SYSTEM_PROMPT = """You answer a question using only the provided memory context.

Rules:
- Answer in one short phrase or sentence, no preamble.
- If the context does not contain the answer, reply exactly: "I don't know."
- Do not guess, and do not use outside knowledge.
- Prefer the fact that directly answers the question.
"""


def render_context(result: Any) -> str:
    """Turn a ``recall()`` result (or a list of facts) into reader context.

    Accepts the dict returned by ``InfinityDB.recall`` (uses ``results``),
    a list of fact strings, or a list of result dicts with a ``fact`` key.
    """
    if isinstance(result, dict):
        items = result.get("results", [])
    else:
        items = result
    lines: list[str] = []
    for item in items or []:
        if isinstance(item, str):
            text = item
        elif isinstance(item, dict):
            text = str(item.get("fact") or item.get("text") or "").strip()
        else:
            text = str(item).strip()
        if text:
            lines.append(f"- {text}")
    return "\n".join(lines)


def chat_reader(
    *,
    base_url: str,
    model: str,
    api_key: str | None = None,
    api_key_env: str | None = None,
    timeout: float = 60.0,
    temperature: float = 0.0,
    system_prompt: str = _SYSTEM_PROMPT,
) -> Callable[[str, Any], str]:
    """Build a reader that answers questions from recalled context.

    Returns a callable ``answer(question, context) -> str``. ``context`` may be
    a recall result dict, a list of facts, or a pre-rendered string.
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url cannot be empty")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model cannot be empty")
    url = base_url.rstrip("/") + "/chat/completions"

    def _user_agent() -> str:
        try:
            from infinitydb import __version__

            return f"infinitydb/{__version__}"
        except Exception:  # noqa: BLE001
            return "infinitydb-reader"

    def answer(question: str, context: Any) -> str:
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question cannot be empty")
        ctx = context if isinstance(context, str) else render_context(context)
        if not ctx.strip():
            ctx = "(no memory retrieved)"
        key = api_key or (os.environ.get(api_key_env) if api_key_env else None)
        body = json.dumps(
            {
                "model": model,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": f"Memory context:\n{ctx}\n\nQuestion: {question}",
                    },
                ],
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": _user_agent()}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"reader request failed with HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"reader endpoint unreachable: {exc.reason}") from exc
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("reader reply had no message content") from exc
        return str(content).strip()

    return answer


def openai_reader(
    model: str = "gpt-4o-mini",
    *,
    api_key: str | None = None,
    api_key_env: str = "OPENAI_API_KEY",
    base_url: str = "https://api.openai.com/v1",
    **kwargs: Any,
) -> Callable[[str, Any], str]:
    """Hosted OpenAI-compatible reader. Needs a key; raises if it is missing."""
    if not api_key and not os.environ.get(api_key_env):
        raise RuntimeError(
            f"{api_key_env} is not set: pass api_key=..., set the variable, or "
            "use ollama_reader() for a local model"
        )
    return chat_reader(
        base_url=base_url, model=model, api_key=api_key, api_key_env=api_key_env, **kwargs
    )


def ollama_reader(
    model: str = "llama3.2:3b",
    *,
    base_url: str = "http://127.0.0.1:11434/v1",
    **kwargs: Any,
) -> Callable[[str, Any], str]:
    """Local, free reader for an Ollama (or compatible) server — no key."""
    return chat_reader(base_url=base_url, model=model, **kwargs)


def token_f1(prediction: str, gold: str) -> float:
    """Token-level F1, the same loose metric used in the LoCoMo arena."""
    pred_tokens = re.findall(r"\w+", prediction.lower())
    gold_tokens = re.findall(r"\w+", gold.lower())
    if not pred_tokens or not gold_tokens:
        return 0.0
    common = 0
    gold_counts: dict[str, int] = {}
    for tok in gold_tokens:
        gold_counts[tok] = gold_counts.get(tok, 0) + 1
    for tok in pred_tokens:
        if gold_counts.get(tok, 0) > 0:
            common += 1
            gold_counts[tok] -= 1
    if common == 0:
        return 0.0
    precision = common / len(pred_tokens)
    recall = common / len(gold_tokens)
    return 2 * precision * recall / (precision + recall)


def gold_in_answer(prediction: str, gold: str) -> bool:
    """Whether the gold answer string appears in the prediction (case-insensitive)."""
    if not gold or not prediction:
        return False
    return gold.strip().lower() in prediction.strip().lower()


def main(argv: list[str] | None = None) -> int:
    """Verify a reader backend end to end: ``python -m infinitydb.reader --check``."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        prog="python -m infinitydb.reader",
        description="Check an OpenAI-compatible reader backend before using it.",
    )
    parser.add_argument("--check", action="store_true", help="run one sample answer")
    parser.add_argument("--backend", choices=["openai", "ollama"], default="openai")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--key-env", default="OPENAI_API_KEY")
    parser.add_argument(
        "--question", default="Where does the user work?"
    )
    parser.add_argument(
        "--context",
        default="- Caroline works at a veterinary clinic in Bristol.",
    )
    args = parser.parse_args(argv)

    if not args.check:
        parser.print_help()
        return 2
    try:
        if args.backend == "ollama":
            reader = ollama_reader(
                model=args.model or "llama3.2:3b",
                **({"base_url": args.base_url} if args.base_url else {}),
            )
        else:
            reader = openai_reader(
                model=args.model or "gpt-4o-mini",
                api_key_env=args.key_env,
                **({"base_url": args.base_url} if args.base_url else {}),
            )
        answer = reader(args.question, args.context)
    except (RuntimeError, ValueError) as exc:
        print(f"reader check FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"answer": answer}, indent=2))
    print("OK: reader answered the sample question")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
