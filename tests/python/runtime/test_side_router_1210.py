"""The side router: only a clear SEPARATE from the model sends a mid-run
message to its own agent; anything else stays with the run."""
from aiforge_core.runtime import chat_side_router as r


def _model(monkeypatch, answer):
    from aiforge_core.llm import client
    monkeypatch.setenv("AIFORGE_CHAT_AUTO_SIDE", "1")   # off suite-wide (conftest)
    calls = []

    def complete(role, msgs, **k):
        calls.append(msgs[-1]["content"])
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(client, "complete", complete)
    monkeypatch.setattr(r, "running_work", lambda sid: "- fix the failing Maven build in billing/")
    monkeypatch.setattr(r, "_parallel_ok", lambda role: True)   # a free model slot
    return calls


def test_separate_only_on_a_clear_word(monkeypatch):
    calls = _model(monkeypatch, "SEPARATE")
    assert r.is_separate(1, "what does the retry helper in net/http.py do exactly?")
    assert "fix the failing Maven build" in calls[0]
    _model(monkeypatch, "RELATED")
    assert not r.is_separate(1, "what does the retry helper in net/http.py do exactly?")
    _model(monkeypatch, "hmm, not sure")
    assert not r.is_separate(1, "what does the retry helper in net/http.py do exactly?")
    _model(monkeypatch, RuntimeError("down"))
    assert not r.is_separate(1, "what does the retry helper in net/http.py do exactly?")


def test_short_or_leaning_messages_never_call_the_model(monkeypatch):
    calls = _model(monkeypatch, "SEPARATE")
    for text in ("use port 8080", "also update the README for this change please",
                 "instead of maven run gradle for the whole thing",
                 "don't touch the tests in the billing module ok"):
        assert not r.is_separate(1, text)
    assert calls == []


def test_off_switch_and_no_running_work(monkeypatch):
    calls = _model(monkeypatch, "SEPARATE")
    monkeypatch.setenv("AIFORGE_CHAT_AUTO_SIDE", "0")
    assert not r.is_separate(1, "what does the retry helper in net/http.py do exactly?")
    monkeypatch.delenv("AIFORGE_CHAT_AUTO_SIDE")
    monkeypatch.setattr(r, "running_work", lambda sid: "")
    assert not r.is_separate(1, "what does the retry helper in net/http.py do exactly?")
    assert calls == []


def test_spawn_without_parallel_slots_runs_now(monkeypatch):
    from aiforge_core.runtime.chat_agent._tools import _spawn
    monkeypatch.setattr(_spawn, "_parallel_slots", lambda: False)
    monkeypatch.setattr(_spawn, "_wait_nested", lambda t, m, c: {"ok": True, "answer": "done"})
    monkeypatch.setattr(_spawn, "_fire_side", lambda t, m: (_ for _ in ()).throw(AssertionError))
    out = _spawn._t_spawn_task({"task": "summarise docs/api.md for the user", "wait": False}, ".")
    assert out["ok"] and "not in parallel" in out["note"]
    monkeypatch.setattr(_spawn, "_parallel_slots", lambda: True)
    fired = []
    monkeypatch.setattr(_spawn, "_fire_side", lambda t, m: fired.append(t) or {"ok": True})
    _spawn._t_spawn_task({"task": "summarise docs/api.md for the user", "wait": False}, ".")
    assert fired
