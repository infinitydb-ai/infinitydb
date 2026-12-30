"""Tests for the reader module (no network)."""

from __future__ import annotations

import json
import urllib.request

from infinitydb import reader


def _mock_response(monkeypatch, answer_text: str) -> None:
    class _Resp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    payload = {"choices": [{"message": {"content": answer_text}}]}
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: _Resp(json.dumps(payload).encode()),
    )


def test_chat_reader_returns_answer(monkeypatch):
    _mock_response(monkeypatch, "Bristol")
    r = reader.chat_reader(base_url="http://localhost:11434/v1", model="m")
    assert r("Where does Caroline work?", "- Caroline works at a clinic in Bristol.") == "Bristol"


def test_render_context_from_recall_dict():
    recall = {"results": [{"fact": "Caroline works in Bristol"}, "Melanie paints"]}
    ctx = reader.render_context(recall)
    assert "Caroline works in Bristol" in ctx
    assert "Melanie paints" in ctx


def test_render_context_from_strings():
    assert "fact one" in reader.render_context(["fact one", "fact two"])


def test_token_f1_and_gold_in_answer():
    assert reader.token_f1("08 May 2023", "7 May 2023") > 0.0
    assert reader.gold_in_answer("She went on 07 May 2023.", "7 May 2023") is True
    assert reader.gold_in_answer("nothing", "gold") is False


def test_openai_reader_requires_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    try:
        reader.openai_reader()
    except RuntimeError as exc:
        assert "OPENAI_API_KEY" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_empty_context_still_answers(monkeypatch):
    _mock_response(monkeypatch, "I don't know.")
    r = reader.chat_reader(base_url="http://localhost:11434/v1", model="m")
    assert r("anything", "") == "I don't know."
