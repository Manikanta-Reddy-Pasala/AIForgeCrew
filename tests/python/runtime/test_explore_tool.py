"""explore: a read-only helper agent answers a code question in its own context."""
from __future__ import annotations

import pytest

from aiforge_core.runtime.chat_agent._tools import _explore, _spawn


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_EXPLORE", "on")
    seen = {}

    def fake_child(prompt, mode, cwd, steps):
        seen.update(prompt=prompt, mode=mode, cwd=cwd, steps=steps)
        return seen.get("answer", "It is in a.py:3"), ""
    monkeypatch.setattr(_spawn, "run_child", fake_child)
    return seen


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("AIFORGE_CHAT_EXPLORE", raising=False)
    res = _explore._t_explore({"question": "where is income computed?"}, ".")
    assert not res["ok"] and "turned off" in res["error"]


def test_the_helper_runs_read_only_with_the_brief_and_a_small_budget(on):
    res = _explore._t_explore({"question": "where is income computed?", "path": "src"}, "/r")
    assert res["ok"] and res["answer"] == "It is in a.py:3"
    assert on["mode"] == "plan" and on["cwd"] == "/r" and on["steps"] == 16
    assert on["prompt"].startswith("You are an EXPLORE helper")
    assert "where is income computed?" in on["prompt"] and "(Start in: src)" in on["prompt"]


def test_a_long_answer_is_cut(on, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_EXPLORE_CHARS", "1000")
    on["answer"] = "x" * 5000
    res = _explore._t_explore({"question": "where is income computed?"}, ".")
    assert res["ok"] and len(res["answer"]) < 1100 and "narrower question" in res["answer"]


def test_a_question_is_required(on):
    assert not _explore._t_explore({"question": "x"}, ".")["ok"]


def test_no_helper_inside_a_helper(on):
    token = _spawn.nested_slot()
    try:
        res = _explore._t_explore({"question": "where is income computed?"}, ".")
    finally:
        _spawn._SPAWN_DEPTH.reset(token)
    assert not res["ok"] and "inside a helper" in res["error"]


def test_offered_only_when_on_and_allowed_read_only(monkeypatch):
    from aiforge_core.runtime.chat_agent._registry import _READONLY_TOOLS, TOOLS
    from aiforge_core.runtime.chat_agent._tools._schemas import (
        NATIVE_TOOL_SCHEMAS,
        filter_native,
    )
    from aiforge_core.runtime.tools import tool_policy

    def names():
        return {s["function"]["name"]
                for s in filter_native(NATIVE_TOOL_SCHEMAS, mode="act", text="fix it")}
    monkeypatch.delenv("AIFORGE_CHAT_EXPLORE", raising=False)
    assert "explore" not in names()
    monkeypatch.setenv("AIFORGE_CHAT_EXPLORE", "on")
    assert "explore" in names()
    assert "explore" in TOOLS and "explore" in _READONLY_TOOLS
    assert tool_policy.decide("explore", {"question": "q"})["policy"] == tool_policy.ALLOW


def test_spawn_task_still_runs_its_side_agent(monkeypatch):
    seen = {}
    monkeypatch.setattr(_spawn, "run_child",
                        lambda p, m, c, s: (seen.update(p=p, m=m) or "done", ""))
    res = _spawn._t_spawn_task({"task": "summarise the README file", "mode": "plan"}, ".")
    assert res["ok"] and res["answer"] == "done" and seen["m"] == "plan"
    assert seen["p"].startswith("You are a SIDE AGENT")
