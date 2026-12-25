"""Owner, 12-25: a chat gives up at once, and marks tasks done that are not.

The causes: lean mode (the default) turned the done check off, so the first
reply that left work ended the turn, "Keep going" included; and with no check
the close-out marked every part of the request done, whatever the reply said.
These run the loop with the production defaults (``lean.apply()``), which the
suite's conftest otherwise replaces."""
from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest

from aiforge_core.runtime import chat_keep_going
from aiforge_core.runtime.chat_agent import core, lean
from aiforge_core.runtime.chat_agent._turn import _done_check, _finish, _items, _tasks

GOAL = ("Do these:\n1. Write a README.md for the project\n"
        "2. Fix the bug in add() in app.py\n3. Add tests for add() in test_app.py")
README = 'ACTION: file_write\nARGS_JSON: {"path": "README.md", "content": "calc\\n"}'
GIVES_UP = "FINAL: I added the README. The add() bug and the tests remain to be done."


@pytest.fixture
def production(monkeypatch):
    """The switches a real server runs with."""
    saved = dict(os.environ)
    for key in (*lean.LEAN_OFF, *core.CORE_OFF, *core.CORE_ON, "AIFORGE_CHAT_DONE_CHECK",
                "AIFORGE_CHAT_LEAN", "AIFORGE_CHAT_CORE"):
        os.environ.pop(key, None)
    lean.apply()
    yield
    os.environ.clear()
    os.environ.update(saved)


def _repo(tmp_path):
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a - b\n")
    for cmd in ("git init -q", "git config user.email t@t", "git config user.name t",
                "git add -A", "git commit -qm i"):
        subprocess.run(cmd.split(), cwd=tmp_path, check=True)
    return str(tmp_path)


def _turn(tmp_path, monkeypatch, replies, said, sid=1225, sent=None):
    """Run one turn; ``said(reply)`` is the done check's verdict. Returns the
    model-call count, the board as the UI has it, and the answer."""
    from aiforge_core.runtime.chat_agent._loop import run_chat_agent
    calls = []

    def model(role, convo, **kw):
        calls.append(1)
        if sent is not None:
            sent[:] = convo
        return replies[min(len(calls), len(replies)) - 1]
    monkeypatch.setattr(_done_check, "verdict", lambda role, goal, reply, *a, **k: said(reply))
    board, answer, thoughts = {}, "", []
    for ev in run_chat_agent([{"role": "user", "content": GOAL}], cwd=_repo(tmp_path),
                             complete_fn=model, session_id=sid):
        for item in ev.get("items") or [] if ev.get("type") == "subtasks" else []:
            board[item["slug"]] = item["status"]
        if ev.get("type") == "subtask_update":
            board[ev["slug"]] = ev["status"]
        if ev.get("type") == "message":
            answer = ev["text"]
        if ev.get("type") == "thought":
            thoughts.append(ev.get("text") or "")
    return len(calls), board, answer, thoughts


def test_the_done_check_is_on_in_production(production):
    assert _done_check.enabled()


def test_giving_up_is_sent_back_and_never_marks_the_rest_done(production, tmp_path, monkeypatch):
    sent = []
    calls, board, answer, _ = _turn(tmp_path, monkeypatch, [README, GIVES_UP],
                                    lambda reply: "unfinished", sent=sent)
    assert calls > 2                                       # not accepted at once
    assert any("Fix the bug in add()" in str(m["content"]) and "Not marked done" in str(m["content"])
               for m in sent)                              # told what is left
    assert "done" not in board.values()
    assert "add()" in answer.split("Not confirmed as done:")[1]


def test_a_finished_answer_still_closes_the_parts(production, tmp_path, monkeypatch):
    calls, board, answer, _ = _turn(
        tmp_path, monkeypatch, [README, "FINAL: All three are finished."], lambda reply: "done")
    assert set(board.values()) == {"done"} and "Not confirmed" not in answer


def test_keep_going_starts_over_in_production(production, tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_PERSIST_RETRIES", "1")
    chat_keep_going.set_for(1226, True)
    try:
        *_, thoughts = _turn(tmp_path, monkeypatch, [README, GIVES_UP],
                             lambda reply: "unfinished", sid=1226)
    finally:
        chat_keep_going.set_for(1226, False)
    assert any("keep going" in t and "fresh start" in t for t in thoughts)


def test_a_check_without_a_clear_word_leaves_the_parts_unconfirmed(production, tmp_path, monkeypatch):
    _, board, answer, _ = _turn(tmp_path, monkeypatch, [README, GIVES_UP], lambda reply: "")
    assert "done" not in board.values() and "Not confirmed as done:" in answer
    assert _finish._strip_own_notes("Hi.\n\n_Not confirmed as done: a._") == "Hi."


@pytest.mark.parametrize("ended", [{"wrapping_up": True}, {"deadline_final": 9}])
def test_a_turn_cut_short_never_closes_the_parts(ended):
    st = SimpleNamespace(done_check_ran=True, done_check_said="done", **ended)
    assert not _done_check.parts_may_close(st)             # an earlier reply's verdict


def test_an_unclear_verdict_is_asked_once_more(monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_DONE_CHECK", "1")
    words = iter(["", "unfinished"])
    monkeypatch.setattr(_done_check, "verdict", lambda *a, **k: next(words))
    st = SimpleNamespace(convo=[], session_id=7, goal="fix all errors", role="chat",
                         action_counts={"x": 1})
    gen = _done_check.gate(st, {"text": "Two errors left."})
    with pytest.raises(StopIteration) as stop:
        while True:
            next(gen)
    assert stop.value.value == "continue"


def test_named_things_in_the_code_do_not_skip_the_check_while_work_is_open(monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_DONE_CHECK", "1")
    st = SimpleNamespace(session_id=7, contract_checked=5, contract_gaps=[], board={})
    assert not _done_check._applies(st, None, False)       # the spec check stands in
    for status in ("pending", "failed"):
        st.board = {"part-2": {"title": "tests", "status": status}}
        assert _done_check._applies(st, None, False)


def test_the_check_is_told_what_the_agent_marked_failed():
    st = SimpleNamespace(session_id=None, action_counts={}, board={
        "part-2": {"title": "add tests", "status": "failed"}})
    assert "MARKED FAILED BY THE AGENT: part-2: add tests" in _done_check._measured(st)


# ── the board ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("extra", [{}, {"decision": "use sqlite instead"}])
def test_a_call_without_a_status_does_not_close_an_item(extra):
    board = {"a": {"title": "A", "status": "running"}}
    result, _ = _tasks.apply_progress(board, {"slug": "a", **extra})
    assert board["a"]["status"] == "running" and result["status"] == "running"
    assert "status" in result["note"]


def _big(tmp_path, log=()):
    board = {s: {"title": s, "status": "running"} for s in ("a", "b", "c")}
    return SimpleNamespace(board=board, cwd=str(tmp_path), readonly_mode=False, builder=None,
                           item_log=list(log), item_seen={}, item_start=0, item_prev_start=None,
                           item_rejects={}, item_reset_pending=False, item_resets=0,
                           item_last_closed=None, item_fresh_close=False, file_hashes={},
                           tree_hashes={}, tree_pending=False)


def _close(st, slug="a"):
    st.board[slug]["status"] = "done"
    return _items.review_progress(st, {"ok": True, "slug": slug, "status": "done"}, [])


def test_an_item_with_nothing_run_for_it_is_refused_once(monkeypatch, tmp_path):
    monkeypatch.delenv("AIFORGE_CHAT_BOARD_STRICT", raising=False)
    st = _big(tmp_path)
    result, events = _close(st)
    assert result["ok"] is False and st.board["a"]["status"] == "running"
    assert events[0]["status"] == "running"
    result, _ = _close(st)                                 # it says so again: a question, say
    assert result["ok"] and st.board["a"]["note"].startswith("UNVERIFIED")


def test_an_item_that_only_looked_things_up_is_not_refused(monkeypatch, tmp_path):
    monkeypatch.delenv("AIFORGE_CHAT_BOARD_STRICT", raising=False)
    st = _big(tmp_path)
    _items.note_evidence(st, "file_read", {"path": "a.py"}, {"ok": True, "content": "x"})
    assert _close(st)[0]["ok"] is True


def test_an_item_closed_on_red_tests_reopens_when_the_turn_ends_red(monkeypatch, tmp_path):
    monkeypatch.delenv("AIFORGE_CHAT_BOARD_STRICT", raising=False)
    red, green = ("test", "red", "1 failed"), ("test", "green", "5 passed")
    st = _big(tmp_path, [red])
    assert _close(st)[0]["ok"] is False
    assert _close(st)[0]["ok"] is True                     # "the red one is another item's"
    assert [e["slug"] for e in _items.reopen_red(st)] == ["a"]
    assert st.board["a"]["status"] == "pending"
    st = _big(tmp_path, [red])
    _close(st), _close(st)
    st.item_log.append(green)                              # green by the end: it stands
    assert _items.reopen_red(st) == [] and st.board["a"]["status"] == "done"


def test_core_mode_keeps_the_evidence_check():
    assert "AIFORGE_CHAT_ITEM_VERIFY" not in core.CORE_OFF


def test_real_work_by_commands_refills_the_send_backs():
    st = SimpleNamespace(edits_made=0, action_counts={"run_command|a": 1})
    assert _finish.finish_budget_left(st) and _finish.finish_budget_left(st)
    assert not _finish.finish_budget_left(st)
    st.action_counts["run_command|b"] = _finish._REFILL_ACTIONS
    assert _finish.finish_budget_left(st)


@pytest.mark.parametrize("text,state", [
    ("Added the test; 4 passed.", "done"),
    ("(stopped: used up Quick mode's 8-step budget)", "stopped"),
    ("(stopped after repeated attempts: I could not move this forward.)", "stopped"),
    ("⚠ the model did not respond", "stopped"),
    ("Half of it.\n\n_Harness check: this answer does not look finished._", "stopped"),
    ("Half of it.\n\n_Not done from the task list: tests._", "stopped"),
])
def test_a_side_task_that_gave_up_is_not_done(monkeypatch, text, state):
    from aiforge_core.api.routes._chat import _side_tasks
    from aiforge_core.runtime import chat_store
    monkeypatch.setattr(_side_tasks, "_is_running", lambda sid: False)
    monkeypatch.setattr(chat_store, "get_messages",
                        lambda sid: [{"role": "assistant", "content": text}])
    monkeypatch.setattr(chat_store, "set_session_task", lambda *a: None)
    child = {"id": 3, "parent_id": 1, "task": {"state": "running"}}
    assert _side_tasks._settle_finished(child)["task"]["state"] == state
