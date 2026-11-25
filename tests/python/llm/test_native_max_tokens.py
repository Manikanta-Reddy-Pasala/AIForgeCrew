"""Native tool-calling requests carry max_tokens.

They sent none, so the server's own default applied. mlx_lm.server's is 512
tokens: every longer reply (a file write, a multi-edit, a script) came back
cut, often empty, and the chat loop went round asking again.
"""
from __future__ import annotations

import json

import pytest

from aiforge_core.llm import client as c
from aiforge_core.llm.types import Endpoint


@pytest.fixture
def sent(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AIFORGE_LLM_MAX_TOKENS", "8192")
    monkeypatch.setenv("AIFORGE_LOCAL_CTX_WINDOW", "131072")
    monkeypatch.delenv("AIFORGE_LLM_SEND_MAX_TOKENS", raising=False)
    monkeypatch.setenv("AIFORGE_LLM_MODEL_CHAIN", "0")
    bodies: list = []
    refuse: list = []

    def fake_post(ep, messages, temperature, max_tokens, top_p, ex,
                  payload, timeout_s, role, meter):
        body = json.loads(payload)
        bodies.append(body)
        if refuse and "max_tokens" in body:
            raise RuntimeError(refuse[0])
        return {"choices": [{"message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}]}
    monkeypatch.setattr(c, "resolve", lambda role: Endpoint(
        base_url="http://127.0.0.1:1234/v1", api_key="k", model="m",
        provider="openai_compatible", role="chat", extras={}))
    monkeypatch.setattr(c, "_native_post", fake_post)
    monkeypatch.setattr(c, "_record_usage", lambda *a, **k: None)
    return bodies, refuse


def _call(**kw):
    return c._complete_raw_once("chat", [{"role": "user", "content": "hi"}],
                                tools=[{"type": "function", "function": {"name": "x"}}],
                                **kw)


def test_the_setting_is_sent_when_the_caller_sets_none(sent):
    bodies, _ = sent
    _call()
    assert bodies[-1]["max_tokens"] == 8192


def test_an_explicit_max_tokens_is_kept(sent):
    bodies, _ = sent
    _call(max_tokens=64)
    assert bodies[-1]["max_tokens"] == 64


def test_the_cap_leaves_room_for_the_prompt(sent, monkeypatch):
    bodies, _ = sent
    monkeypatch.setenv("AIFORGE_LOCAL_CTX_WINDOW", "20000")
    c._complete_raw_once("chat", [{"role": "user", "content": "x" * 48000}])
    assert 4096 <= bodies[-1]["max_tokens"] < 8192


def test_a_long_chat_still_gets_room_for_an_edit(sent, monkeypatch):
    """A 430K-char request (about 107K tokens) in a 125K window: ~17K left,
    not the 1024 floor the old chars/3 estimate fell to."""
    bodies, _ = sent
    monkeypatch.setenv("AIFORGE_LOCAL_CTX_WINDOW", "125000")
    c._complete_raw_once("chat", [{"role": "user", "content": "x" * 430000}])
    assert bodies[-1]["max_tokens"] == 8192


def test_it_can_be_turned_off(sent, monkeypatch):
    bodies, _ = sent
    monkeypatch.setenv("AIFORGE_LLM_SEND_MAX_TOKENS", "0")
    _call()
    assert "max_tokens" not in bodies[-1]


def test_a_server_that_refuses_it_gets_the_request_without_it(sent):
    bodies, refuse = sent
    refuse.append("HTTP 400: max_tokens is too large for this model")
    out = _call()
    assert out["content"] == "ok"
    assert "max_tokens" in bodies[0] and "max_tokens" not in bodies[-1]


def test_other_errors_are_not_retried_without_it(sent):
    bodies, refuse = sent
    refuse.append("HTTP 500: boom")
    with pytest.raises(RuntimeError):
        _call()
    assert all("max_tokens" in b for b in bodies)
