"""Review fixes (12-10) for mid-run, late and side messages: each test pins one
fix — the run's own chat and cancel token, no message lost at the end of a
run, the late turn runs the way its run did."""
from __future__ import annotations

import contextvars
import queue
import threading
import time

import pytest

from aiforge_core.runtime import chat_cancel, chat_interject, chat_runs, chat_steer, request_context
from aiforge_core.runtime import chat_late_steers as late


@pytest.fixture(autouse=True)
def _no_watchdog(monkeypatch):
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)


class _Req:
    def __init__(self):
        self.contents = []


# 1 ── the team callback and subtask_update read the run's own chat ─────────

def test_steer_callback_reads_the_bound_chat_not_the_env(monkeypatch):
    from aiforge_core.runtime import chat_steer_callback as csc
    mine, other = 812_001, 812_002
    monkeypatch.setenv("AIFORGE_CURRENT_SESSION", str(other))   # another chat's turn
    for sid in (mine, other):
        chat_interject.set_steerable(sid, True)
    chat_interject.push(mine, "mine")
    chat_interject.push(other, "not mine")
    cb = csc.make_steer_before_model_callback("doer")

    def run():
        request_context.set_session_id(mine)
        cb(llm_request=_Req())
    try:
        contextvars.Context().run(run)
        assert chat_interject.peek_texts(other) == ["not mine"]   # untouched
        assert chat_interject.peek_texts(mine) == []
        assert chat_interject.pop_applied(mine) == ["mine"]
    finally:
        chat_interject.clear(mine)
        chat_interject.clear(other)


def test_subtask_update_emits_to_the_bound_chat(monkeypatch):
    from aiforge_core.runtime import chat_approve
    from aiforge_core.runtime.doer_tools import _tools
    from aiforge_core.tickets import store, subtasks
    monkeypatch.setenv("AIFORGE_CURRENT_TICKET", "T-1")
    monkeypatch.setenv("AIFORGE_CURRENT_SESSION", "812099")
    monkeypatch.setattr(store, "get", lambda ident: type("T", (), {"id": 1})())
    monkeypatch.setattr(subtasks, "update_subtask", lambda *a, **k: {"ok": True})
    sent = []
    monkeypatch.setattr(chat_approve, "emit", lambda sid, ev: sent.append(sid))

    def run():
        request_context.set_session_id(812_003)
        _tools.subtask_update("a", "done")
    contextvars.Context().run(run)
    assert sent == [812_003]


# 2 + 7 ── a team run's unread messages start the next turn; close is atomic ──

def test_close_takes_the_queue_and_refuses_later_messages_in_one_step():
    sid = 812_010
    chat_interject.set_steerable(sid, True)
    chat_interject.push(sid, "one more thing")
    assert chat_interject.close(sid) == [("steer", "one more thing")]
    assert not chat_interject.push(sid, "too late", require_steerable=True)
    assert chat_interject.run_ended(sid)          # so the side route takes the late path
    assert chat_interject.close(sid) == []


def test_team_turn_close_keeps_a_late_message(monkeypatch):
    from aiforge_core.runtime import chat_persist, handoff_store
    from aiforge_core.runtime import chat_pipeline_turn as cpt
    monkeypatch.setattr(late, "_starter", lambda *a: None)
    monkeypatch.setattr(handoff_store, "close_team_turn", lambda *a, **k: None)
    saved = []
    monkeypatch.setattr(chat_persist, "persist_turn", lambda **k: saved.append(k["steps"]))
    sid = 812_011
    run = chat_runs.start(sid)
    run.turn_opts = {"mode": "team"}
    chat_interject.set_steerable(sid, True)
    chat_interject.push(sid, "and add a changelog entry")
    q: queue.Queue = queue.Queue()
    steps: list = []
    try:
        cpt._close_turn(sid, "/tmp", "p", "done", steps, [], True, time.time(), q, run)
        want = chat_steer.reply_event(["and add a changelog entry"], chat_steer.LATE_AUTOSENT)
        assert saved and want in saved[0]
        assert q.get_nowait() == want
        kept = late._KEPT.pop(sid)
        assert kept["texts"] == ["and add a changelog entry"]
        assert kept["opts"]["mode"] == "team"
    finally:
        late._KEPT.pop(sid, None)
        run.finish()


def test_team_fallback_turn_keeps_a_late_message(monkeypatch):
    from aiforge_core.runtime import chat_persist
    from aiforge_core.runtime import chat_pipeline_turn as cpt
    monkeypatch.setattr(late, "_starter", lambda *a: None)
    saved = []
    monkeypatch.setattr(chat_persist, "persist_turn", lambda **k: saved.append(k["steps"]))
    sid = 812_012
    chat_interject.set_steerable(sid, True)
    chat_interject.push(sid, "use the staging db")
    try:
        ev = cpt._persist_fallback_turn(sid, "/tmp", "p", "ok", [], time.time())
        assert ev is not None and ev["text"] == chat_steer.LATE_AUTOSENT
        assert ev in saved[0]
        assert late._KEPT[sid]["texts"] == ["use the staging db"]
    finally:
        late._KEPT.pop(sid, None)


# 3 ── a killed run reads and finishes only its own state ────────────────────

def test_a_killed_run_reads_its_own_cancel_token_after_a_new_turn_starts():
    sid = 812_020
    old = chat_cancel.start(sid)
    seen = {}

    def old_thread():
        chat_cancel.bind(sid, old)
        chat_cancel.cancel_all()                  # kill-all
        new = chat_cancel.start(sid)              # the next turn of the chat
        seen["old_reads"] = chat_cancel.is_cancelled(sid)
        seen["new"] = new
    t = threading.Thread(target=contextvars.Context().run, args=(old_thread,))
    t.start()
    t.join()
    try:
        assert seen["old_reads"] is True          # the killed run stops
        assert chat_cancel.is_cancelled(sid) is False   # the new one does not
        assert chat_cancel.get(sid) is seen["new"]
    finally:
        chat_cancel.finish(sid)


def test_a_killed_producer_does_not_clear_the_new_runs_state(monkeypatch):
    from aiforge_core.api.routes._chat import _turn_events as te
    from aiforge_core.runtime import chat_persist, chat_worktree
    monkeypatch.setattr(chat_persist, "persist_turn", lambda **k: None)
    monkeypatch.setattr(chat_worktree, "seal_for_session", lambda *a, **k: None)
    sid = 812_021
    old_run = chat_runs.start(sid)
    old_run.cancel_token = chat_cancel.start(sid)
    chat_runs.finish_all()                         # kill-all
    new_token = chat_cancel.start(sid)             # a new turn
    new_run = chat_runs.start(sid)
    new_run.cancel_token = new_token
    chat_interject.set_steerable(sid, True)
    chat_interject.push(sid, "for the new run")
    try:
        te._persist_produce_turn(sid, "/tmp", "p", "", [], False, False,
                                 {"parallel": False}, "simple", time.time(), True,
                                 old_run)
        assert chat_cancel.get(sid) is new_token
        assert chat_interject.is_steerable(sid)
        assert chat_interject.peek_texts(sid) == ["for the new run"]
        # its own run: finished and closed as before
        te._persist_produce_turn(sid, "/tmp", "p", "", [], False, False,
                                 {"parallel": False}, "simple", time.time(), True,
                                 new_run)
        assert chat_cancel.get(sid) is None and not chat_interject.is_steerable(sid)
    finally:
        new_run.finish()
        chat_cancel.finish(sid)
        chat_interject.clear(sid)


# 4 ── the side router with one model slot ───────────────────────────────────

def test_router_makes_no_model_call_with_one_slot(monkeypatch):
    from aiforge_core.llm import client, slots
    from aiforge_core.runtime import chat_side_router as r
    monkeypatch.setenv("AIFORGE_CHAT_AUTO_SIDE", "1")
    monkeypatch.setattr(r, "running_work", lambda sid: "- fix the build")
    monkeypatch.setattr(slots, "parallel_ok", lambda *roles: False)
    calls = []
    monkeypatch.setattr(client, "complete", lambda *a, **k: calls.append(a) or "SEPARATE")
    assert not r.is_separate(1, "what does the retry helper in net/http.py do exactly?")
    assert calls == []                  # it would have waited behind the run


# 5 ── a late message is never dropped ───────────────────────────────────────

def test_undelivered_late_message_is_stored_with_a_notice(monkeypatch):
    from aiforge_core.runtime import chat_store
    monkeypatch.setattr(late, "_HANDOFF_S", 0.0)
    monkeypatch.setattr(late, "_starter", lambda *a: None)
    monkeypatch.setattr(chat_runs, "settle", lambda sid, timeout=0: False)
    monkeypatch.setattr(chat_runs, "is_running", lambda sid: False)
    rows = []
    monkeypatch.setattr(chat_store, "add_message",
                        lambda sid, role, text, *a, **k: rows.append((role, text, k.get("mode"))))
    assert late.deliver(812_030, ["deploy it too"], {"mode": "plan"}) is False
    assert rows == [("user", "deploy it too", "plan"),
                    ("assistant", late.NOT_STARTED, "plan")]


def test_undelivered_late_message_waits_for_a_run_that_reads_none(monkeypatch):
    monkeypatch.setattr(late, "_HANDOFF_S", 0.0)
    monkeypatch.setattr(late, "_starter", lambda *a: None)
    monkeypatch.setattr(chat_runs, "settle", lambda sid, timeout=0: False)
    monkeypatch.setattr(chat_runs, "is_running", lambda sid: True)
    try:
        assert late.deliver(812_031, ["deploy it too"], {"mode": "simple"}) is False
        assert late._KEPT[812_031]["texts"] == ["deploy it too"]   # next finish
    finally:
        late._KEPT.pop(812_031, None)


# 6 ── the late turn runs the way its run did ────────────────────────────────

def test_late_turn_uses_the_runs_mode_and_options(monkeypatch):
    from aiforge_core.api.routes._chat import _message as m
    from aiforge_core.runtime import chat_keep_going
    body = m._SessionMsgBody(content="x", mode="simple", quick=True)
    opts = m._turn_opts(body)
    assert opts == {"mode": "simple", "quick": True}     # not a plan auto-upgrade
    assert m._turn_opts(m._SessionMsgBody(content="x", mode="team"))["mode"] == "team"
    got = []
    monkeypatch.setattr(m, "_message_turn", lambda sid, b: got.append(b))
    monkeypatch.setattr(chat_keep_going, "on", lambda sid: False)
    m._start_late_turn(5, "also y", {"mode": "team", "quick": True})
    assert got[0].mode == "team" and got[0].quick is True and got[0].content == "also y"


def test_kept_options_reach_the_starter(monkeypatch):
    started = []
    monkeypatch.setattr(late, "_starter", lambda sid, text, opts: started.append(opts))
    monkeypatch.setattr(late, "_mode_of", lambda sid: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(chat_runs, "settle", lambda sid, timeout=0: True)
    assert late.keep(812_040, ["a"], {"mode": "team", "quick": True})
    late._on_finish(812_040)
    assert started == [{"mode": "team", "quick": True}]
