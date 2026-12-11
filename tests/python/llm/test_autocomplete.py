"""Editor inline completion (llm/autocomplete + POST /api/complete).

The model call is faked at ``_engine._http_post`` (status, json) so every rule —
template choice, FIM→chat fallback, budget, slot priority, cache, latest-wins,
disconnect — is checked without a server.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from aiforge_core.llm import autocomplete as ac
from aiforge_core.llm.autocomplete import _engine as E
from aiforge_core.llm.autocomplete import _post as P
from aiforge_core.llm.autocomplete import _templates as T
from aiforge_core.llm.autocomplete._cache import CompletionCache
from aiforge_core.llm.types import Endpoint


def _ep(model: str = "qwen2.5-coder-7b") -> Endpoint:
    return Endpoint(base_url="http://fake:1/v1", api_key="not-needed", model=model,
                    provider="openai_compatible", role="chat", extras={})


class FakeServer:
    """Answers /completions and /chat/completions; records what was asked."""

    def __init__(self, fim="return a + b", chat="return a + b", fim_status=200,
                 delay=0.0, finish="stop"):
        self.fim, self.chat, self.fim_status, self.delay = fim, chat, fim_status, delay
        self.finish = finish
        self.calls: list[tuple[str, dict]] = []
        self.cancelled = 0

    async def __call__(self, ep, path, body):
        self.calls.append((path, body))
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if path == "/completions":
            if self.fim_status != 200:
                return self.fim_status, {"error": "not found"}
            return 200, {"choices": [{"text": self.fim, "finish_reason": self.finish}]}
        return 200, {"choices": [{"message": {"content": self.chat},
                                  "finish_reason": self.finish}]}


@pytest.fixture(autouse=True)
def _iso(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    for k in ("AIFORGE_AUTOCOMPLETE_FIM", "AIFORGE_AUTOCOMPLETE_MODEL",
              "AIFORGE_AUTOCOMPLETE_BUDGET_MS", "AIFORGE_AUTOCOMPLETE_MAX_INFLIGHT"):
        monkeypatch.delenv(k, raising=False)
    ac.reset()
    yield
    ac.reset()


@pytest.fixture
def server(monkeypatch):
    srv = FakeServer()
    monkeypatch.setattr(E, "_http_post", srv)
    monkeypatch.setattr(E, "endpoint", lambda role: _ep())
    monkeypatch.setattr(E, "slot_busy", lambda role: False)
    return srv


def _run(coro):
    return asyncio.run(coro)


# ── templates ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("model,name", [
    ("Qwen2.5-Coder-7B-Instruct-4bit", "qwen"),
    ("qwen3-coder:30b", "qwen"),
    ("deepseek-coder-v2-lite", "deepseek"),
    ("codellama-13b", "codellama"),
    ("bigcode/starcoder2-3b", "starcoder"),
    ("codestral-22b", "codestral"),
])
def test_template_by_model_name(model, name):
    assert T.choose(model, "auto").name == name


def test_unknown_name_is_probed_and_settings_override():
    assert T.choose("os-fast", "auto") == T.PROBE
    assert T.choose("qwen2.5-coder", "chat") == T.CHAT
    assert T.choose("os-fast", "deepseek").name == "deepseek"
    per = "q38-coder=qwen; os-fast=chat"
    assert T.choose("q38-coder", per).name == "qwen"
    assert T.choose("os-fast", per) == T.CHAT
    assert T.choose("other", per) == T.PROBE


def test_render_puts_prefix_and_suffix_in_their_slots():
    q = T.TEMPLATES["qwen"].render("a(", ")", [("b.py", "x = 1")])
    assert q == "<|file_sep|>b.py\nx = 1\n<|fim_prefix|>a(<|fim_suffix|>)<|fim_middle|>"
    assert T.TEMPLATES["codellama"].render("P", "S") == "<PRE> P <SUF>S <MID>"
    # A family with no repo format drops the extra files.
    assert T.TEMPLATES["deepseek"].render("P", "S", [("b", "x")]).startswith("<｜fim▁begin｜>P")


# ── post-processing ───────────────────────────────────────────────────────

def test_fences_and_think_blocks_are_stripped():
    raw = "<think>hmm</think>```python\nreturn a + b\n```"
    assert P.clean(raw, "def f(a, b):\n    ", "", chat=True) == "return a + b"


def test_chat_echo_of_the_current_line_is_dropped():
    prefix = "def add(a, b):\n    return "
    assert P.clean("return a + b", prefix, "", chat=True) == "a + b"
    assert P.clean("def add(a, b):\n    return a + b", prefix, "", chat=True) == "a + b"


def test_an_answer_cut_by_max_tokens_loses_its_partial_line(server):
    server.finish = "length"
    server.fim = "m = xs[0]\n        for (int i = 1; i <"
    r = _run(ac.engine().complete(ac.Request(prefix="    int max(int[] xs) {\n        ")))
    assert r.completion == "m = xs[0]"
    assert P.drop_partial_line("only one line cut") == "only one line cut"


def test_cut_where_the_suffix_already_has_the_code():
    assert P.clean("foo(a, b)", "x = ", ")\n", chat=False) == "foo(a, b"
    prefix = "def f():\n    "
    suffix = "\n    return y\n"
    raw = "y = 1\n    return y"
    assert P.clean(raw, prefix, suffix, chat=False) == "y = 1"


def test_multi_line_stops_at_blank_line_and_dedent():
    prefix = "def f(n):\n    "
    raw = "if n < 2:\n        return n\n    return f(n-1)\n\ndef g():\n    pass"
    assert P.clean(raw, prefix, "", chat=False) == \
        "if n < 2:\n        return n\n    return f(n-1)"
    # cursor at the end of a line with code: a new statement at that line's
    # own level is the next statement, not this completion.
    assert P.clean("\n    return 1\nprint(f())", "def f():", "", chat=False) == "\n    return 1"


def test_a_closer_is_kept_once_unless_the_suffix_closes():
    prefix = "    if (x) {"
    raw = "\n        y();\n    }\n    z();"
    assert P.clean(raw, prefix, "", chat=False) == "\n        y();\n    }"
    assert P.clean(raw, prefix, "\n    }\n", chat=False) == "\n        y();"


def test_max_lines_caps_the_answer():
    raw = "\n".join(f"a{i} = {i}" for i in range(10))
    assert P.clean(raw, "", "", chat=False, max_lines=3).count("\n") == 2


def test_blank_answer_is_empty():
    assert P.clean("```\n\n```", "x", "", chat=True) == ""


# ── cache ─────────────────────────────────────────────────────────────────

def test_cache_exact_typed_ahead_and_lru():
    c = CompletionCache(size=2)
    c.put("s", "def f():\n    ret", "\n", "urn 1")
    assert c.get("s", "def f():\n    ret", "\n") == "urn 1"
    # typed the first two chars of the suggestion: the rest is still valid
    assert c.get("s", "def f():\n    retur", "\n") == "n 1"
    # typed something else: miss
    assert c.get("s", "def f():\n    retx", "\n") is None
    # other scope (model) never hits
    assert c.get("t", "def f():\n    ret", "\n") is None
    c.put("s", "a", "", "1")
    c.put("s", "b", "", "2")
    assert c.get("s", "def f():\n    ret", "\n") is None    # evicted
    assert len(c) == 2


def test_trim_keeps_whole_lines():
    pre = "line1\nline2\nline3 cur"
    p, s = ac.trim(pre, "after1\nafter2\nafter3", 12, 10)
    assert p == "line3 cur"
    assert s == "after1\n"


# ── engine ────────────────────────────────────────────────────────────────

def test_fim_on_a_named_model_and_cache_hit(server):
    r = _run(ac.engine().complete(ac.Request(prefix="def add(a, b):\n    ", suffix="\n")))
    assert (r.completion, r.mode) == ("return a + b", "fim:qwen")
    path, body = server.calls[0]
    assert path == "/completions"
    assert body["prompt"].startswith("<|fim_prefix|>def add")
    assert body["temperature"] == 0 and body["max_tokens"] == ac.DEFAULT_MAX_TOKENS
    assert len(body["stop"]) <= 4
    r2 = _run(ac.engine().complete(ac.Request(prefix="def add(a, b):\n    ", suffix="\n")))
    assert r2.cached and r2.completion == "return a + b"
    assert len(server.calls) == 1


def test_no_completions_endpoint_falls_back_to_chat_and_remembers(server):
    server.fim_status = 404
    server.chat = "```python\nreturn a + b\n```"
    r = _run(ac.engine().complete(ac.Request(prefix="def add(a, b):\n    ")))
    assert (r.completion, r.mode) == ("return a + b", "chat")
    assert [p for p, _ in server.calls] == ["/completions", "/chat/completions"]
    server.calls.clear()
    _run(ac.engine().complete(ac.Request(prefix="def sub(a, b):\n    ")))
    assert [p for p, _ in server.calls] == ["/chat/completions"]


def test_unknown_model_probe_success_is_remembered(monkeypatch, server):
    monkeypatch.setattr(E, "endpoint", lambda role: _ep("os-fast"))
    r = _run(ac.engine().complete(ac.Request(prefix="x = ")))
    assert r.mode == "fim:qwen"
    assert E._remembered("http://fake:1/v1", "os-fast") == "qwen"


def test_template_tokens_in_the_answer_mean_wrong_family(monkeypatch, server):
    monkeypatch.setattr(E, "endpoint", lambda role: _ep("os-fast"))
    server.fim = "<|fim_suffix|> junk"
    server.chat = "42"
    r = _run(ac.engine().complete(ac.Request(prefix="x = ")))
    assert (r.completion, r.mode) == ("42", "chat")
    assert E._remembered("http://fake:1/v1", "os-fast") == T.CHAT


def test_chat_setting_skips_fim(monkeypatch, server):
    monkeypatch.setenv("AIFORGE_AUTOCOMPLETE_FIM", "chat")
    server.chat = "1"
    _run(ac.engine().complete(ac.Request(prefix="x = ")))
    assert [p for p, _ in server.calls] == ["/chat/completions"]
    msgs = server.calls[0][1]["messages"]
    assert "<CURSOR>" in msgs[1]["content"] and "ONLY" in msgs[0]["content"]


def test_budget_returns_empty_fast_and_cancels_the_call(monkeypatch, server):
    monkeypatch.setenv("AIFORGE_AUTOCOMPLETE_BUDGET_MS", "150")
    server.delay = 2.0
    t0 = time.perf_counter()
    r = _run(ac.engine().complete(ac.Request(prefix="x = ")))
    assert time.perf_counter() - t0 < 1.0
    assert (r.completion, r.skipped) == ("", "timeout")
    assert server.cancelled == 1


def test_slot_busy_returns_at_once_without_a_request(monkeypatch, server):
    monkeypatch.setattr(E, "slot_busy", lambda role: True)
    r = _run(ac.engine().complete(ac.Request(prefix="x = ")))
    assert (r.completion, r.skipped, r.mode) == ("", "busy", "skip")
    assert server.calls == []


def test_slot_busy_rule(monkeypatch):
    from aiforge_core.llm import hooks, interactive_gate, slots
    monkeypatch.setattr(interactive_gate, "since_last", lambda now=None: float("inf"))
    monkeypatch.setattr(hooks, "is_foreground_active", lambda: False)
    assert E.slot_busy("chat") is False                 # nobody is being served
    monkeypatch.setattr(hooks, "is_foreground_active", lambda: True)
    monkeypatch.setattr(slots, "llm_slots", lambda role="chat": 1)
    assert E.slot_busy("chat") is True                  # one slot, taken
    monkeypatch.setattr(slots, "llm_slots", lambda role="chat": 4)
    assert E.slot_busy("chat") is False                 # spare slots
    monkeypatch.setattr(slots, "llm_slots", lambda role="chat": 1)
    monkeypatch.setattr(slots, "same_server", lambda a, b: False)
    assert E.slot_busy("autocomplete") is False         # its own server
    monkeypatch.setattr(slots, "same_server", lambda a, b: True)
    assert E.slot_busy("autocomplete") is True
    # a model call from another process (team runner) just went out
    monkeypatch.setattr(hooks, "is_foreground_active", lambda: False)
    monkeypatch.setattr(interactive_gate, "since_last", lambda now=None: 0.5)
    assert E.slot_busy("chat") is True


def test_latest_request_wins(monkeypatch, server):
    monkeypatch.setenv("AIFORGE_AUTOCOMPLETE_MAX_INFLIGHT", "1")
    server.delay = 0.3

    async def both():
        eng = ac.engine()
        first = asyncio.ensure_future(eng.complete(ac.Request(prefix="a = ")))
        await asyncio.sleep(0.05)
        second = await eng.complete(ac.Request(prefix="b = "))
        return await first, second

    first, second = _run(both())
    assert first.skipped == "cancelled"
    assert second.completion == "return a + b"


def test_role_falls_back_to_chat_unless_autocomplete_has_a_model(monkeypatch):
    assert ac.role_for_request() == "chat"
    monkeypatch.setenv("AIFORGE_AUTOCOMPLETE_MODEL", "small-coder")
    assert ac.role_for_request() == "autocomplete"


def test_autocomplete_is_a_configurable_fast_role():
    from aiforge_core.config import agent_config
    from aiforge_core.config._model_roles import is_fast_role
    assert "autocomplete" in agent_config.archetypes()
    assert is_fast_role("autocomplete")


# ── API route ─────────────────────────────────────────────────────────────

def test_route_cancels_when_the_editor_disconnects(server):
    from aiforge_core.api.routes import complete as route
    server.delay = 5.0

    class Gone:
        def __init__(self):
            self.n = 0

        async def is_disconnected(self):
            self.n += 1
            return self.n > 2

    body = route.CompleteBody(prefix="x = ")
    t0 = time.perf_counter()
    out = _run(route.complete(body, Gone()))
    assert time.perf_counter() - t0 < 1.0
    assert out["completion"] == "" and out["skipped"] == "cancelled"
    assert server.cancelled == 1


def _app(monkeypatch, tmp_path):
    import importlib
    monkeypatch.delenv("AIFORGE_PG_URL", raising=False)
    monkeypatch.delenv("AIFORGE_FORCE_PG", raising=False)
    monkeypatch.setenv("AIFORGE_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("AIFORGE_MEMORY_DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.delenv("AIFORGE_BIND_HOST", raising=False)
    import aiforge_core.api.api as api
    importlib.reload(api)
    return api


def test_route_requires_the_api_token(monkeypatch, tmp_path, server):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("AIFORGE_API_TOKEN", "s3cr3t")
    api = _app(monkeypatch, tmp_path)
    client = TestClient(api.app)
    body = {"path": "a.py", "language": "python", "prefix": "def add(a, b):\n    ",
            "suffix": "\n", "max_tokens": 32}
    assert client.post("/api/complete", json=body).status_code == 401
    r = client.post("/api/complete", json=body, headers={"Authorization": "Bearer s3cr3t"})
    assert r.status_code == 200
    assert r.json()["completion"] == "return a + b"
    assert server.calls[0][1]["max_tokens"] == 32
    s = client.get("/api/complete/stats", headers={"Authorization": "Bearer s3cr3t"})
    assert s.status_code == 200 and s.json()["requests"] >= 1
