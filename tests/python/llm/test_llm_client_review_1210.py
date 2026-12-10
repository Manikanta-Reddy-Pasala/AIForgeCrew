"""Review fixes in the LLM client (12-10): outage kept across the chain, the
text path's reasoning-over-cap rescue, the native chain's no-resend rules,
stream-cut verdicts and tool-call deltas without a usable index."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from aiforge_core.config import model_registry
from aiforge_core.llm import client as c
from aiforge_core.llm import model_outage, reasoning
from aiforge_core.llm.client import _attempt, _chain, _missing
from aiforge_core.llm.client._http_stream import (
    TIMEOUT_SHIPPED_ATTR,
    ReasoningOverCap,
    _StreamAssembler,
)
from aiforge_core.llm.types import Endpoint


def _ep(model="m1"):
    return Endpoint(base_url="http://127.0.0.1:1234/v1", api_key="k", model=model,
                    provider="openai_compatible", role="chat", extras={})


# ── 2. the first outage survives a later candidate's own failure ─────────────

def test_a_later_config_error_does_not_hide_the_primary_outage():
    shipped: dict = {}
    down = ConnectionRefusedError(111, "Connection refused")
    wrong_id = urllib.error.HTTPError("u", 404, "nf", {},
                                      io.BytesIO(b'{"error": "model not found"}'))
    _attempt._note_transport_failure(shipped, down)
    _attempt._note_transport_failure(shipped, wrong_id)
    assert shipped["exc"] is wrong_id and shipped["outage"] is down
    err = _missing._exhausted_error("chat", _ep(), None, None, 1, shipped)
    assert err.transport_error is down
    assert model_outage.classify(err) == model_outage.OUTAGE


def test_without_an_outage_the_last_error_is_still_reported():
    shipped: dict = {}
    wrong_id = urllib.error.HTTPError("u", 401, "auth", {}, io.BytesIO(b""))
    _attempt._note_transport_failure(shipped, wrong_id)
    assert "outage" not in shipped
    err = _missing._exhausted_error("chat", _ep(), None, None, 0, shipped)
    assert err.transport_error is wrong_id


# ── 3. text path: reasoning over the cap → once more with thinking off ───────

def test_text_path_reasks_with_thinking_off_after_reasoning_over_cap(monkeypatch):
    seen = []

    def post(ep, payload, timeout_s, **kw):
        seen.append(reasoning._OFF.get())
        if len(seen) == 1:
            raise ReasoningOverCap("too long")
        return {"choices": [{"message": {"content": "the answer"}}]}

    monkeypatch.setattr(c, "_post_with_retry", post)
    monkeypatch.setattr(c, "_record_usage", lambda *a, **k: None)
    out = c._try_post(_ep(), [{"role": "user", "content": "q"}], temperature=None,
                      max_tokens=None, top_p=None, extras=None, timeout_s=5,
                      role="chat", source="primary", shipped={})
    assert out is not None and out[0] == "the answer"
    assert seen == [False, True]


def test_text_path_over_cap_twice_is_a_failed_attempt_not_a_crash(monkeypatch):
    def post(ep, payload, timeout_s, **kw):
        raise ReasoningOverCap("too long")

    monkeypatch.setattr(c, "_post_with_retry", post)
    shipped: dict = {}
    out = c._try_post(_ep(), [{"role": "user", "content": "q"}], temperature=None,
                      max_tokens=None, top_p=None, extras=None, timeout_s=5,
                      role="chat", source="primary", shipped=shipped)
    assert out is None and isinstance(shipped["exc"], ReasoningOverCap)


# ── 4. native chain: no re-send after shipped timeout / overflow / image ─────

@pytest.fixture
def _two_models(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("AIFORGE_LLM_MODEL_CHAIN", raising=False)
    rows = [{"id": "a", "model": "m1", "base_url": "", "api_key": ""},
            {"id": "b", "model": "m2", "base_url": "", "api_key": ""}]
    monkeypatch.setattr(model_registry, "_load", lambda: [dict(r) for r in rows])
    posts: list = []

    def post(ep, payload, timeout_s, **kw):
        posts.append(json.loads(payload)["model"])
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    monkeypatch.setattr(c, "_post_with_retry", post)
    return posts


def _payload(content="q"):
    return json.dumps({"model": "m1", "messages": [
        {"role": "user", "content": content}]}).encode()


def _shipped_timeout():
    exc = TimeoutError("read timed out")
    setattr(exc, TIMEOUT_SHIPPED_ATTR, True)
    return exc


def _overflow():
    return urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(
        b'{"error": "maximum context length is 32768 tokens"}'))


@pytest.mark.parametrize("exc", [_shipped_timeout, _overflow])
def test_native_chain_skips_a_failure_a_resend_cannot_fix(_two_models, exc):
    out = _chain._native_model_chain("chat", _ep(), _payload(), 5, meter=[None],
                                     exc=exc())
    assert out is None and _two_models == []


def test_native_chain_skips_an_image_request(_two_models):
    img = [{"type": "text", "text": "what is this"},
           {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]
    out = _chain._native_model_chain("chat", _ep(), _payload(img), 5, meter=[None],
                                     exc=ConnectionRefusedError(111, "refused"))
    assert out is None and _two_models == []


def test_native_chain_still_runs_on_a_plain_outage(_two_models):
    out = _chain._native_model_chain("chat", _ep(), _payload(), 5, meter=[None],
                                     exc=ConnectionRefusedError(111, "refused"))
    assert out is not None and _two_models == ["m2"]


# ── 7. a stream the server cut mid-answer is an outage, not "other" ──────────

@pytest.mark.parametrize("msg", [
    "model stream ended before the answer was complete",
    "model stream was cut off mid-response",
])
def test_a_cut_stream_is_classed_as_an_outage(msg):
    assert model_outage.classify(ConnectionError(msg)) == model_outage.OUTAGE


def test_an_error_chunk_from_the_server_is_not_an_outage_by_wording():
    exc = ConnectionError("stream error from the model server: bad tool schema")
    assert model_outage.classify(exc) != model_outage.OUTAGE


# ── 8. tool-call deltas: missing / null index, parsed arguments ──────────────

def _delta(*calls):
    return {"choices": [{"index": 0, "delta": {"tool_calls": list(calls)}}]}


def test_deltas_without_an_index_continue_the_open_call():
    asm = _StreamAssembler(lambda k, t: None)
    asm.feed(_delta({"id": "t1", "function": {"name": "read", "arguments": '{"pa'}}))
    asm.feed(_delta({"function": {"arguments": 'th": "a"}'}}))
    calls = asm.body()["choices"][0]["message"]["tool_calls"]
    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "a"}


def test_a_null_index_does_not_crash_and_a_new_id_opens_a_new_call():
    asm = _StreamAssembler(lambda k, t: None)
    asm.feed(_delta({"index": None, "id": "t1",
                     "function": {"name": "read", "arguments": "{}"}}))
    asm.feed(_delta({"index": None, "id": "t2",
                     "function": {"name": "grep", "arguments": "{}"}}))
    calls = asm.body()["choices"][0]["message"]["tool_calls"]
    assert [x["id"] for x in calls] == ["t1", "t2"]
    assert [x["function"]["name"] for x in calls] == ["read", "grep"]


def test_arguments_sent_as_an_object_are_kept_as_json_text():
    asm = _StreamAssembler(lambda k, t: None)
    asm.feed(_delta({"index": 0, "id": "t1",
                     "function": {"name": "read", "arguments": {"path": "a"}}}))
    calls = asm.body()["choices"][0]["message"]["tool_calls"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "a"}
