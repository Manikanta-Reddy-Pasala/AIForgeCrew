"""batch_tools: several read-only calls in one step. The list is declarative
(no code), each inner call goes through every gate a normal call does, and a
string "$N.key" argument is filled from an earlier call's result."""
from __future__ import annotations

import json

import pytest

from aiforge_core.runtime import chat_agent as ca
from aiforge_core.runtime.chat_agent._tools import _batch_tools as BT


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def load():\n    return 'alpha'\n")
    (tmp_path / "src" / "b.py").write_text("def save():\n    return 'beta'\n")
    (tmp_path / "notes.txt").write_text("gamma\n")
    return tmp_path


def _batch(*calls):
    return "ACTION: batch_tools\nARGS_JSON: " + json.dumps({"calls": list(calls)})


def _scripted(*replies):
    """A text-protocol fake model; records what it was shown each call."""
    seen = []
    seq = list(replies)

    def fn(role, convo):
        seen.append("\n".join(str(m.get("content")) for m in convo))
        return seq.pop(0) if seq else "FINAL: done"
    return fn, seen


def _run(tmp, fn, **kw):
    return list(ca.run_chat_agent([{"role": "user", "content": "look around"}],
                                  cwd=str(tmp), complete_fn=fn, **kw))


def _tools(evs):
    return [(e["name"], e["args"]) for e in evs if e.get("type") == "tool"]


# ─────────────────────────── plan / dataflow ───────────────────────────────

def test_plan_accepts_reads_and_refuses_the_rest(monkeypatch):
    calls, err = BT.plan({"calls": [{"tool": "file_read", "args": {"path": "a"}},
                                    {"name": "grep", "arguments": '{"pattern": "x"}'},
                                    {"tool": "run_command", "args": {"cmd": "git log -3"}}]})
    assert not err and [c["tool"] for c in calls] == ["file_read", "grep", "run_command"]
    for bad, why in [
        ({"tool": "file_write", "args": {"path": "a", "content": "x"}}, "cannot run in a batch"),
        ({"tool": "run_command", "args": {"cmd": "rm -rf build"}}, "cannot run in a batch"),
        ({"tool": "batch_tools", "args": {"calls": []}}, "cannot run in a batch"),
        ({"tool": "no_such_tool", "args": {}}, "unknown tool"),
        ({"tool": "grep", "args": "{not json"}, "args must be a JSON object"),
        ({"tool": "read_files", "args": {"paths": "$2.files"}}, "EARLIER call"),
    ]:
        assert why in BT.plan({"calls": [bad]})[1]
    assert "missing" in BT.plan({})[1]
    monkeypatch.setenv("AIFORGE_BATCH_TOOLS_MAX", "2")
    assert "at most 2" in BT.plan({"calls": [{"tool": "list_dir", "args": {}}] * 3})[1]


def test_substitute_fills_references():
    results = {1: {"ok": True, "matches": ["src/a.py:1:def load", "src/a.py:9:x",
                                           "src/b.py:2:y"], "base": "/r"},
               2: {"ok": True, "entries": ["a", "b"], "meta": {"n": 3}}}
    assert BT.substitute("$1.files", results) == ["src/a.py", "src/b.py"]
    assert BT.substitute({"p": "$2.entries[-1]", "q": ["$2.meta.n"]}, results) == {
        "p": "b", "q": [3]}
    assert BT.substitute("in ${1.base}/x and ${2.meta}", results) == 'in /r/x and {"n": 3}'
    assert BT.substitute("grep a$ or $x", results) == "grep a$ or $x"
    with pytest.raises(BT.RefError, match="no key 'nope'"):
        BT.substitute("$1.nope", results)
    with pytest.raises(BT.RefError, match="did not run"):
        BT.substitute("$3", results)
    assert BT.refs_in({"a": ["$1.x", "keep ${2.y}"], "b": "grep a$"}) == [1, 2]


def test_run_command_needs_every_spelling_read_only():
    assert BT.allowed("run_command", {"cmd": "git log -3"})
    assert not BT.allowed("run_command", {"cmd": "ls", "command": "rm -rf x"})
    assert not BT.allowed("run_command", {})
    assert not BT.allowed("run_command", "ls")


def _queued_state(*calls):
    """The loop's batch bookkeeping for ``calls``, as after_call leaves it,
    without going through plan() (so a call plan would refuse can be fed in)."""
    from types import SimpleNamespace

    from aiforge_core.runtime.chat_agent._native import _action_text
    texts = [_action_text(t, a) for t, a in calls]
    st = SimpleNamespace(pending_steps=list(texts), convo=[], tool_batch={
        "queue": list(texts), "numbers": list(range(1, len(texts) + 1)),
        "results": {}, "current": None, "chars": 0, "max_chars": 10**6})
    return st, texts


def test_a_call_that_stops_being_read_only_after_substitution_is_refused():
    from aiforge_core.runtime.chat_agent._prompt import _parse
    from aiforge_core.runtime.chat_agent._turn import _tool_batch as TB
    st, texts = _queued_state(("file_read", {"path": "cmd.txt"}),
                              ("run_command", {"cmd": "$1.content"}))
    assert TB.on_pop(st, st.pending_steps.pop(0)) is texts[0]
    TB.after_call(st, "file_read", {}, {"ok": True, "content": "rm -rf build"})
    step = _parse(TB.on_pop(st, st.pending_steps.pop(0)))
    assert step["tool"] == "batch_tools" and "_refused" in step["args"]
    out = BT._t_batch_tools(step["args"], ".")
    assert out["ok"] is False and "no longer read-only" in out["error"]


def test_a_call_still_read_only_after_substitution_runs_filled():
    from aiforge_core.runtime.chat_agent._prompt import _parse
    from aiforge_core.runtime.chat_agent._turn import _tool_batch as TB
    st, _ = _queued_state(("file_read", {"path": "cmd.txt"}),
                          ("run_command", {"cmd": "$1.content"}))
    TB.on_pop(st, st.pending_steps.pop(0))
    TB.after_call(st, "file_read", {}, {"ok": True, "content": "git log -3"})
    step = _parse(TB.on_pop(st, st.pending_steps.pop(0)))
    assert step["tool"] == "run_command" and step["args"]["cmd"] == "git log -3"


def test_the_handler_only_checks():
    out = BT._t_batch_tools({"calls": [{"tool": "list_dir", "args": {"path": "."}}]}, ".")
    assert out["ok"] and out["queued"] == 1 and out["calls"][0]["tool"] == "list_dir"
    assert BT._t_batch_tools({"calls": "nope"}, ".")["ok"] is False


# ─────────────────────────── in the loop ───────────────────────────────────

def test_a_batch_runs_every_call_before_the_next_model_call(repo):
    fn, seen = _scripted(_batch(
        {"tool": "file_read", "args": {"path": "src/a.py"}},
        {"tool": "file_read", "args": {"path": "src/b.py"}},
        {"tool": "list_dir", "args": {"path": "."}}), "FINAL: read them")
    evs = _run(repo, fn)
    names = [n for n, _ in _tools(evs)]
    assert names == ["batch_tools", "file_read", "file_read", "list_dir"]
    assert len(seen) == 2, "three reads cost one model call"
    assert "alpha" in seen[1] and "beta" in seen[1] and "notes.txt" in seen[1]
    assert [e["text"] for e in evs if e.get("type") == "message"][-1] == "read them"


def test_dataflow_from_grep_to_read_files(repo):
    fn, seen = _scripted(_batch(
        {"tool": "grep", "args": {"pattern": "def (load|save)", "path": "src"}},
        {"tool": "read_files", "args": {"paths": "$1.files"}}))
    evs = _run(repo, fn)
    rf = [a for n, a in _tools(evs) if n == "read_files"]
    assert rf and sorted(p.replace(str(repo) + "/", "") for p in rf[0]["paths"]) == [
        "src/a.py", "src/b.py"]
    assert "alpha" in seen[1] and "beta" in seen[1]


def test_a_bad_reference_is_an_error_result_not_a_crash(repo):
    fn, seen = _scripted(_batch(
        {"tool": "list_dir", "args": {"path": "."}},
        {"tool": "read_files", "args": {"paths": "$1.nothing_here"}}))
    evs = _run(repo, fn)
    errs = [e["result"] for e in evs if e.get("type") == "tool" and e["name"] == "batch_tools"
            and not e["result"].get("ok")]
    assert errs and "no key 'nothing_here'" in errs[0]["error"]


def test_every_inner_call_meets_the_policy_gate_and_a_denial_stops_the_rest(repo, monkeypatch):
    from aiforge_core.runtime.tools import tool_policy
    asked = []
    real = tool_policy.decide

    def spy(name, args=None, *a, **k):
        asked.append(name)
        if name == "grep":
            return {"policy": tool_policy.DENY, "reason": "denied in this test"}
        return real(name, args, *a, **k)
    monkeypatch.setattr(tool_policy, "decide", spy)
    fn, seen = _scripted(_batch(
        {"tool": "file_read", "args": {"path": "notes.txt"}},
        {"tool": "grep", "args": {"pattern": "x"}},
        {"tool": "list_dir", "args": {"path": "src"}}))
    evs = _run(repo, fn)
    for name in ("batch_tools", "file_read", "grep"):
        assert name in asked, (name, asked)
    ran = [n for n, _ in _tools(evs)]
    assert "list_dir" not in ran, "the call after a refused one waits for the model"
    assert "did not run" in seen[1]


def test_plan_mode_and_hooks_apply_to_inner_calls(repo, monkeypatch):
    from aiforge_core.runtime import hooks
    fired = []
    real = hooks.fire

    def spy(event, payload, cwd, *a, **k):
        if event == "PreToolUse":
            fired.append(payload.get("tool"))
        return real(event, payload, cwd, *a, **k)
    monkeypatch.setattr(hooks, "fire", spy)
    fn, _ = _scripted(_batch({"tool": "file_read", "args": {"path": "notes.txt"}},
                             {"tool": "list_dir", "args": {"path": "."}}),
                      "FINAL: the plan")
    evs = _run(repo, fn, mode="plan")
    assert [n for n, _ in _tools(evs)] == ["batch_tools", "file_read", "list_dir"]
    assert {"file_read", "list_dir"} <= set(fired)


def test_a_repeated_read_inside_a_batch_is_caught_by_the_repeat_guard(repo):
    fn, seen = _scripted(
        'ACTION: file_read\nARGS_JSON: {"path": "notes.txt"}',
        _batch({"tool": "file_read", "args": {"path": "notes.txt"}},
               {"tool": "list_dir", "args": {"path": "."}}))
    _run(repo, fn)
    assert "duplicate" in seen[2] or "already" in seen[2]


def test_stop_drops_the_rest_of_a_batch(repo, monkeypatch):
    from aiforge_core.runtime import chat_cancel
    done = []

    def _cancelled(sid):
        return bool(done)
    monkeypatch.setattr(chat_cancel, "is_cancelled", _cancelled)
    fn, _ = _scripted(_batch(*[{"tool": "file_read", "args": {"path": p}}
                               for p in ("notes.txt", "src/a.py", "src/b.py")]))
    evs = []
    for ev in ca.run_chat_agent([{"role": "user", "content": "look"}], cwd=str(repo),
                                complete_fn=fn, session_id=99881):
        evs.append(ev)
        if ev.get("type") == "tool" and ev["name"] == "file_read":
            done.append(1)                     # Stop pressed after the first result
    assert [a["path"] for n, a in _tools(evs) if n == "file_read"] == ["notes.txt"]
    assert any(e.get("type") == "error" and "stopped" in e.get("text", "") for e in evs)


def test_the_output_cap_drops_the_rest(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_BATCH_TOOLS_MAX_CHARS", "2000")
    # Only this cap is under test: switch off the context-tail check, whose
    # size depends on the model context other tests may have left behind.
    from aiforge_core.runtime.chat_agent._turn import _batch as turn_batch
    monkeypatch.setattr(turn_batch, "_tail_budget_chars", lambda *a, **k: 0)
    (repo / "big.txt").write_text("x" * 5000)
    fn, seen = _scripted(_batch({"tool": "file_read", "args": {"path": "big.txt"}},
                                {"tool": "list_dir", "args": {"path": "."}},
                                {"tool": "list_dir", "args": {"path": "src"}}))
    evs = _run(repo, fn)
    assert [n for n, _ in _tools(evs)] == ["batch_tools", "file_read"]
    assert "2 call(s) of your batch_tools did not run" in seen[1]


def test_batch_tools_is_core_and_read_only():
    from aiforge_core.runtime.chat_agent._registry import _READONLY_TOOLS, TOOLS
    from aiforge_core.runtime.chat_agent._tools._schemas import CATALOG, _CORE_ACT, _CORE_READ
    from aiforge_core.runtime.tools.mutating import FILE_WRITE_TOOLS
    assert "batch_tools" in TOOLS and "batch_tools" in _READONLY_TOOLS
    assert "batch_tools" in _CORE_ACT and "batch_tools" in _CORE_READ
    assert "batch_tools" not in FILE_WRITE_TOOLS and "calls" in CATALOG["batch_tools"][1]
