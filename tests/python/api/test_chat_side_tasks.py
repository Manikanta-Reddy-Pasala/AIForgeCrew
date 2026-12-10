"""Side tasks: a second agent run beside the one a chat is on.

A chat session holds one run. A message typed while it is going is handed to
that run: the model working on the task reads it and decides what it means. A
side task (a child chat with its own run) is made only on the user's explicit
action (``as: "task"``) or an explicit cue in the message ("another agent",
"in parallel", "meanwhile"). These tests pin that, what starts now and what
waits, and that a finished task reports back into the parent chat without
cutting into a turn that is still running.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiforge_core.runtime.chat_side_router import is_separate as _REAL_IS_SEPARATE


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("AIFORGE_CHAT_DB_PATH", str(tmp_path / "cfg" / "chat.db"))
    monkeypatch.setenv("AIFORGE_SESSION_COMPACT_ON_SWITCH", "0")
    monkeypatch.setenv("AIFORGE_CHAT_SIDE_TASKS_MAX", "3")
    # The side router's model call is tested on its own (below): here no
    # message is judged separate unless a test says so.
    from aiforge_core.runtime import chat_side_router
    monkeypatch.setattr(chat_side_router, "is_separate", lambda *a, **k: False)
    from aiforge_core.runtime import chat_store
    chat_store.reset_backend_for_tests()
    from aiforge_core.api.routes import chat as ch
    from aiforge_core.api.routes._chat import _side_tasks as st

    running: set = set()
    started: list = []
    monkeypatch.setattr(st, "_is_running", lambda sid: sid in running)

    def _fake_start(child, parent):
        st._set_task(child, state=st.RUNNING)
        running.add(child["id"])
        started.append(child["id"])

    monkeypatch.setattr(st, "_start", _fake_start)
    app = FastAPI()
    app.include_router(ch.router)

    class Env:
        pass

    e = Env()
    e.client, e.st, e.store = TestClient(app), st, chat_store
    e.running, e.started = running, started
    e.cwd = str(tmp_path / "proj")

    def _parent(prompt="refactor the billing module in billing.py", mode="simple"):
        s = chat_store.create_session("main", e.cwd)
        chat_store.add_message(s["id"], "user", prompt, mode=mode)
        running.add(s["id"])
        return s["id"]

    def _finish(sid, answer=None):
        if answer is not None:
            chat_store.add_message(sid, "assistant", answer)
        running.discard(sid)
        st.on_run_finished(sid)

    e.parent, e.finish = _parent, _finish
    yield e
    chat_store.reset_backend_for_tests()


def _state(env, child_id):
    return (env.store.get_session(child_id).get("task") or {}).get("state")


@pytest.mark.parametrize("text,want", [
    ("no, use the v2 endpoint instead", "steer"),
    ("stop", "steer"),
    ("also handle the empty list case", "steer"),
    ("make the button blue", "steer"),
    ("run another agent to check the logs for errors", "task"),
    ("meanwhile summarise the README", "task"),
    # A question or a new request is NOT guessed into a side task from its
    # wording: the running model reads it.
    ("what does the retry helper do?", "steer"),
    ("new task: list the open TODOs", "steer"),
    ("in parallel, count the lines of python", "task"),
    ("start a side task: lint the docs", "task"),
])
def test_steer_or_task(env, text, want):
    assert env.st.classify(text) == want


def test_a_reading_task_starts_beside_the_running_turn(env):
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    assert t["state"] == "running" and t["edits"] is False
    assert env.started == [t["id"]]
    child = env.store.get_session(t["id"])
    assert child["parent_id"] == pid and child["cwd"] == env.cwd


def test_an_editing_task_waits_for_the_editing_turn_then_starts(env):
    pid = env.parent()                                   # parent is editing
    t = env.st.create(pid, "rename the helper function in utils.py")
    assert t["state"] == "queued" and t["edits"] is True and env.started == []
    env.finish(pid, "refactor done")
    assert _state(env, t["id"]) == "running" and env.started == [t["id"]]


def test_an_editing_task_runs_at_once_when_the_turn_only_reads(env):
    pid = env.parent(prompt="explain how billing works")
    t = env.st.create(pid, "rename the helper function in utils.py")
    assert t["state"] == "running"
    # …and a second editing task waits for the first one
    t2 = env.st.create(pid, "fix the typo in the README.md file")
    assert t2["state"] == "queued"
    env.finish(t["id"], "renamed")
    assert _state(env, t2["id"]) == "running"


def test_no_spare_slot_queues_everything(env, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SIDE_TASKS_MAX", "1")
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    assert t["state"] == "queued"
    env.finish(pid, "done")
    assert _state(env, t["id"]) == "running"


def test_the_limit_counts_the_parent(env):
    pid = env.parent()                                   # limit 3: parent + 2
    ids = [env.st.create(pid, f"what is item {i}?")["id"] for i in range(3)]
    assert [_state(env, i) for i in ids] == ["running", "running", "queued"]


def test_result_is_posted_when_the_parent_is_idle_not_mid_turn(env):
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    env.finish(t["id"], "It retries three times with backoff.")
    assert _state(env, t["id"]) == "done"
    rows = env.store.get_messages(pid)
    assert [m["role"] for m in rows] == ["user"]         # parent still running
    env.finish(pid, "refactor done")
    rows = env.store.get_messages(pid)
    assert [m["role"] for m in rows] == ["user", "assistant", "assistant"]
    assert rows[1]["content"] == "refactor done"         # its own answer first
    assert rows[2]["content"].startswith("**Side task:** what does the retry helper do?")
    assert "retries three times" in rows[2]["content"]
    assert rows[2]["steps"][0] == {"type": "side_task", "session_id": t["id"],
                                   "title": "what does the retry helper do?"}
    # posted once
    env.st.on_run_finished(pid)
    assert len(env.store.get_messages(pid)) == 3


def test_a_stopped_task_posts_nothing(env):
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    env.finish(t["id"])                                   # no answer: stopped
    env.finish(pid, "refactor done")
    assert _state(env, t["id"]) == "stopped"
    assert [m["role"] for m in env.store.get_messages(pid)] == ["user", "assistant"]


def test_route_send_when_idle_steer_and_task_when_busy(env, monkeypatch):
    s = env.store.create_session("main", env.cwd)
    r = env.client.post(f"/api/chat/sessions/{s['id']}/side",
                        json={"content": "what is this?"})
    assert r.json() == {"action": "send"}

    pid = env.parent()
    from aiforge_core.runtime import chat_interject
    chat_interject.set_steerable(pid, True)
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "also handle the empty list case"})
    assert r.json()["action"] == "steer" and r.json()["queued"] is True
    # a question goes to the running model too — it is not spun off
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "what does the retry helper do?"})
    assert r.json()["action"] == "steer" and r.json()["queued"] is True
    assert env.started == []
    chat_interject.clear(pid)

    # an explicit cue the user typed starts a side task
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "run another agent to check what the retry helper does"})
    assert r.json()["action"] == "task" and r.json()["task"]["state"] == "running"

    # the user can force either way
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "also handle the empty list case",
                              "as": "task"})
    assert r.json()["action"] == "task"

    tasks = env.client.get(f"/api/chat/sessions/{pid}/tasks").json()
    assert [t["state"] for t in tasks["tasks"]] == ["running", "running"]
    assert tasks["limit"] == 3 and tasks["running"] is True
    assert env.client.post("/api/chat/sessions/9999/side",
                           json={"content": "x"}).status_code == 404


def test_an_unsteerable_run_gets_a_task_instead_of_a_lost_message(env):
    pid = env.parent()                                   # not marked steerable
    from aiforge_core.runtime import chat_interject
    chat_interject.clear(pid)          # (ids repeat across tests: no stale mark)
    chat_interject.set_steerable(pid, False)       # e.g. best-of-N
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "also handle the empty list case"})
    assert r.json()["action"] == "task"


def test_listing_catches_up_after_a_restart(env):
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    # the API restarted: no run is alive, the answer is in the store
    env.store.add_message(t["id"], "assistant", "It retries three times.")
    env.running.clear()
    tasks = env.client.get(f"/api/chat/sessions/{pid}/tasks").json()["tasks"]
    assert tasks[0]["state"] == "done" and tasks[0]["posted"] is True
    assert "retries three times" in tasks[0]["preview"]
    assert "retries three times" in env.store.get_messages(pid)[-1]["content"]


def test_deleting_the_chat_deletes_its_side_tasks(env):
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    env.running.clear()
    assert env.client.delete(f"/api/chat/sessions/{pid}").status_code == 204
    assert env.store.get_session(t["id"]) is None


def test_the_side_agent_is_told_it_is_a_side_task(env):
    pid = env.parent()
    env.store.add_message(pid, "assistant", "I am moving the tax code.")
    pre = env.st._context_preamble(env.store.get_session(pid))
    assert "SIDE TASK" in pre and "moving the tax code" in pre
    assert "do not continue that chat's work" in pre


# ── status questions, steer acknowledgements, and answers shown at once ───────

def test_a_status_question_is_answered_from_the_run_not_queued_or_spun_off(env, monkeypatch):
    from aiforge_core.runtime import chat_interject, chat_runs
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    pid = env.parent()
    run = chat_runs.start(pid)
    run.publish({"type": "tool_start", "name": "run_command",
                 "args": {"cmd": "sleep 70"}, "call_id": 1})
    chat_interject.set_steerable(pid, True)
    for q in ("what's the status?", "status", "how far along are you?"):
        r = env.client.post(f"/api/chat/sessions/{pid}/side", json={"content": q}).json()
        assert r["action"] == "status", q
        assert "**Now:** `run_command` `sleep 70`" in r["text"]
    assert chat_interject.pending(pid) == 0                 # no steer was queued
    assert env.store.child_sessions(pid) == []              # no side agent either
    chat_runs.finish_all()


def test_a_status_question_is_a_task_only_when_the_user_says_so(env, monkeypatch):
    from aiforge_core.runtime import chat_runs
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    pid = env.parent()
    chat_runs.start(pid)
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "what's the status?", "as": "task"}).json()
    assert r["action"] == "task"
    chat_runs.finish_all()


def test_a_steer_says_when_it_will_be_read(env, monkeypatch):
    from aiforge_core.runtime import chat_interject, chat_runs
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    pid = env.parent()
    run = chat_runs.start(pid)
    run.publish({"type": "tool_start", "name": "command_wait",
                 "args": {"id": "bg-6"}, "call_id": 1})
    chat_interject.set_steerable(pid, True)
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "also handle the empty list case"}).json()
    assert r["action"] == "steer" and r["queued"] is True
    assert "waiting for a command to finish" in r["where"]
    assert "command_wait" not in r["where"]
    chat_interject.clear(pid)
    chat_runs.finish_all()


def test_the_status_endpoint(env, monkeypatch):
    from aiforge_core.runtime import chat_runs
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    idle = env.store.create_session("idle", env.cwd)["id"]
    d = env.client.get(f"/api/chat/sessions/{idle}/status").json()
    assert d["running"] is False and "nothing is running" in d["text"]
    pid = env.parent()
    chat_runs.start(pid).publish({"type": "tool_start", "name": "grep",
                                  "args": {"pattern": "TODO"}, "call_id": 1})
    d = env.client.get(f"/api/chat/sessions/{pid}/status").json()
    assert d["running"] is True and "**Now:** `grep` `TODO`" in d["text"]
    assert d["snapshot"]["in_flight"][0]["name"] == "grep"
    assert env.client.get("/api/chat/sessions/9999/status").status_code == 404
    chat_runs.finish_all()


def test_the_side_agent_is_told_what_the_main_run_is_doing(env, monkeypatch):
    from aiforge_core.runtime import chat_runs
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    pid = env.parent()
    chat_runs.start(pid).publish({"type": "tool_start", "name": "write_file",
                                  "args": {"path": "src/tax.py"}, "call_id": 1})
    pre = env.st._context_preamble(env.store.get_session(pid))
    assert "Live status of that chat's running work" in pre
    assert "`write_file` `tax.py`" in pre
    chat_runs.finish_all()
    assert "Live status" not in env.st._context_preamble(env.store.get_session(pid))


def test_a_finished_task_carries_its_whole_answer_for_the_chat_to_show(env):
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    long_answer = "It retries three times with backoff. " * 40
    env.running.discard(t["id"])
    env.store.add_message(t["id"], "assistant", long_answer)
    d = env.client.get(f"/api/chat/sessions/{pid}/tasks").json()["tasks"][0]
    # the main run is still going, so nothing is filed into its history yet…
    assert d["state"] == "done" and d["posted"] is False
    # …but the answer is available to show right away
    assert d["answer"] == long_answer.strip()
    assert len(d["preview"]) <= 240


# ── nothing is guessed from the wording: every message goes to the run ────────

@pytest.mark.parametrize("text", [
    "Answer these 2 questions: 1. what port does the shop API listen on 2. what is the first line of the README",
    "answer 4 questions about the schema, the AI interface, the algorithm and the destination tables",
    "1. schema of the first ClickHouse table\n2. is there a working AI interface\n3. is the algorithm proven",
    "explain how the retry works", "describe the deployment flow", "summarise the open TODOs",
    "list the failing tests", "tell me which services use redis", "show me the schema",
    "can you explain why the build is slow", "do we have a working AI interface",
    "why is it slow", "which tables hold the emitters?", "is there a Rust version yet?",
    "I need to understand how the clustering step decides which pulses belong together, "
    "what thresholds it uses, where those thresholds come from, and how they were tuned "
    "against the 50k run so I can explain it in tomorrow's review meeting with the team",
])
def test_a_request_for_information_goes_to_the_running_model(text):
    """A '?', a list, an opening "explain", a long paragraph: none of it makes
    a side task. The model that is doing the work reads the message."""
    st = __import__("aiforge_core.api.routes._chat._side_tasks", fromlist=["x"])
    assert st.classify(text) == "steer"
    assert st.classify(text, "team") == "steer"


@pytest.mark.parametrize("text", [
    "also handle the empty list case", "make the button blue", "use postgres instead",
    "no, name it apply_discount", "can you also log the date?", "don't touch the tests",
    "add a retry to client.py", "stop", "scratch that, do something else",
    "rename the helper function in utils.py", "go faster",
])
def test_a_correction_still_steers(text):
    assert __import__("aiforge_core.api.routes._chat._side_tasks",
                      fromlist=["x"]).classify(text) == "steer"


# ── a directive steers the running pipeline, even with a '?' ─────────────────

_LIVE_BUG = ("we can't run python application right ? we have rewritten rust "
             "and go based solution use our rust and go solution and implement "
             "it, do not review")


@pytest.mark.parametrize("mode", ["simple", "team"])
@pytest.mark.parametrize("text", [
    _LIVE_BUG,
    "we can't run python application right ?",
    "use the rust one instead, ok?",
    "switch to the go service",
    "implement it, don't review",
    "go with option b",
])
def test_a_directive_steers_even_with_a_question_mark(text, mode):
    from aiforge_core.api.routes._chat import _side_tasks as st
    assert st.classify(text, mode) == "steer"


@pytest.mark.parametrize("text", ["ok", "thanks, looks fine", "carry on"])
def test_a_team_run_steers_by_default(text):
    from aiforge_core.api.routes._chat import _side_tasks as st
    assert st.classify(text, "team") == "steer"


@pytest.mark.parametrize("text", [
    "run another agent to check the logs",
    "meanwhile summarise the README",
    "in parallel, count the lines of python",
    "spin off a side task for the docs",
])
def test_an_explicit_side_cue_is_the_only_wording_that_makes_a_task(text):
    from aiforge_core.api.routes._chat import _side_tasks as st
    assert st.classify(text, "team") == "task"
    assert st.classify(text, "simple") == "task"


_LIVE_MESSAGES = [
    "its ok continue simplfying all files .. use kiss and seperation of ceoncers..",
    "we can't run python application right ? we have rewritten rust and go "
    "based solution use ours",
    "yes continue",
    "last commit is 47 minutes ago, when did you commit",
]


@pytest.mark.parametrize("mode", ["simple", "team"])
@pytest.mark.parametrize("text", _LIVE_MESSAGES)
def test_the_live_messages_steer(text, mode):
    from aiforge_core.api.routes._chat import _side_tasks as st
    assert st.classify(text, mode) == "steer"


@pytest.mark.parametrize("text", _LIVE_MESSAGES)
def test_the_side_route_hands_the_live_messages_to_the_run(env, monkeypatch, text):
    pid = env.parent(prompt="simplify all the modules", mode="team")
    seen = {}

    def _steer(sid, body):
        seen["text"] = body.content
        return {"queued": True}

    from aiforge_core.api.routes._chat import _message
    monkeypatch.setattr(_message, "chat_session_steer", _steer)
    r = env.client.post(f"/api/chat/sessions/{pid}/side", json={"content": text}).json()
    assert r["action"] == "steer" and seen["text"] == text
    assert env.started == [] and env.store.child_sessions(pid) == []


def test_a_mid_run_message_stays_with_the_run_when_the_router_call_fails(env, monkeypatch):
    """The router's model call failing (down, slow, odd answer) never sends a
    mid-run message away: it goes to the run."""
    from aiforge_core.llm import client
    from aiforge_core.runtime import chat_interject, chat_side_router
    monkeypatch.setattr(chat_side_router, "is_separate", _REAL_IS_SEPARATE)  # the real one
    monkeypatch.setenv("AIFORGE_CHAT_AUTO_SIDE", "1")
    monkeypatch.setattr(chat_side_router, "running_work", lambda sid: "- fix the build")

    def boom(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(client, "complete", boom)
    pid = env.parent()
    chat_interject.set_steerable(pid, True)
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "what does the retry helper do?"}).json()
    assert r["action"] == "steer" and r["queued"] is True
    chat_interject.clear(pid)


def test_the_side_route_steers_a_directive_into_a_team_run(env, monkeypatch):
    pid = env.parent(prompt="build the shop", mode="team")
    seen = {}

    def _steer(sid, body):
        seen["text"] = body.content
        return {"queued": True}

    from aiforge_core.api.routes._chat import _message
    monkeypatch.setattr(_message, "chat_session_steer", _steer)
    r = env.client.post(f"/api/chat/sessions/{pid}/side", json={"content": _LIVE_BUG}).json()
    assert r["action"] == "steer" and seen["text"] == _LIVE_BUG
    assert env.started == []


def test_a_running_side_task_never_shows_a_bare_spinner(env):
    import time as _t
    pid = env.parent()
    t = env.st.create(pid, "what does the retry helper do?")
    child = env.store.get_session(t["id"])
    from aiforge_core.runtime import chat_runs
    assert env.st._view(child)["status"] == "starting…"
    run = chat_runs.start(t["id"])
    try:
        run.last_event_at = _t.time() - 120
        run.phase = ""
        s = env.st._view(child)["status"]
        assert "waiting for the model" in s and "queued behind 1" in s
    finally:
        chat_runs.finish(t["id"])


def test_a_mid_run_message_not_given_to_the_run_still_shows_in_the_chat(env, monkeypatch):
    """A side task and a status question are typed in THIS chat: each is kept
    in the run as the user's own bubble (a ``steer`` step with ``routed``),
    the status answer right under its question."""
    from aiforge_core.runtime import chat_interject, chat_runs
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    pid = env.parent()
    chat_runs.start(pid)
    chat_interject.set_steerable(pid, True)
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "also handle the empty list case", "as": "task"}).json()
    assert r["action"] == "task"
    r = env.client.post(f"/api/chat/sessions/{pid}/side", json={"content": "status"}).json()
    assert r["action"] == "status"
    notes = chat_runs.take_notes(pid)
    assert [(n.get("role"), n.get("routed"), n.get("text")) for n in notes] == [
        ("steer", "task", "also handle the empty list case"),
        ("steer", "status", "status"),
        ("reply", None, notes[2]["text"]),
    ]
    chat_runs.finish_all()


def test_a_separate_request_mid_run_starts_its_own_agent(env, monkeypatch):
    from aiforge_core.runtime import chat_interject, chat_runs, chat_side_router
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    monkeypatch.setattr(chat_side_router, "is_separate", lambda *a, **k: True)
    pid = env.parent()
    chat_runs.start(pid)
    chat_interject.set_steerable(pid, True)
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "write a short summary of what docs/api.md covers"}).json()
    assert r["action"] == "task" and r.get("auto") is True
    assert chat_interject.peek_texts(pid) == []          # the run was not disturbed
    chat_interject.clear(pid)
    chat_runs.finish_all()


def test_a_cue_or_a_stop_never_asks_the_router(env, monkeypatch):
    from aiforge_core.runtime import chat_interject, chat_side_router
    asked = []
    monkeypatch.setattr(chat_side_router, "is_separate",
                        lambda *a, **k: asked.append(a) or True)
    pid = env.parent()
    chat_interject.set_steerable(pid, True)
    r = env.client.post(f"/api/chat/sessions/{pid}/side", json={"content": "stop that now"}).json()
    assert r["action"] == "steer" and asked == []
    chat_interject.clear(pid)


# ── review fixes 12-10 ───────────────────────────────────────────────────────

def test_router_answer_after_the_run_ended_is_an_ordinary_turn(env, monkeypatch):
    from aiforge_core.runtime import chat_side_router
    pid = env.parent()

    def separate_but_run_gone(*a, **k):
        env.running.discard(pid)                 # the run ended meanwhile
        return True
    monkeypatch.setattr(chat_side_router, "is_separate", separate_but_run_gone)
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "write a short summary of what docs/api.md covers"}).json()
    assert r == {"action": "send"} and env.store.child_sessions(pid) == []


def test_router_answer_while_the_run_ends_takes_the_late_path(env, monkeypatch):
    import time

    from aiforge_core.runtime import chat_interject, chat_late_steers, chat_runs, chat_side_router
    monkeypatch.setattr(chat_runs, "_ensure_watchdog", lambda: None)
    monkeypatch.setattr(chat_side_router, "is_separate", lambda *a, **k: True)
    monkeypatch.setattr(chat_late_steers, "_starter", lambda *a: None)
    delivered = []
    monkeypatch.setattr(chat_late_steers, "deliver",
                        lambda sid, texts, opts=None: delivered.append((texts, opts)))
    pid = env.parent()
    run = chat_runs.start(pid)
    run.turn_opts = {"mode": "plan"}
    q = run.subscribe()
    run.publish({"type": "done"})               # answered: note() keeps nothing now
    chat_interject.set_steerable(pid, True)
    chat_interject.close(pid)                   # the run is saving its answer
    r = env.client.post(f"/api/chat/sessions/{pid}/side",
                        json={"content": "write a short summary of what docs/api.md covers"}).json()
    assert r["action"] == "steer" and r["late"] and env.store.child_sessions(pid) == []
    for _ in range(50):
        if delivered:
            break
        time.sleep(0.02)
    assert delivered and delivered[0][1] == {"mode": "plan"}
    seen = []
    while not q.empty():
        seen.append(q.get_nowait())
    assert any(isinstance(e, dict) and e.get("role") == "reply" for e in seen)   # shown live
    chat_runs.finish_all()


def test_stop_stops_the_side_tasks_the_router_started(env, monkeypatch):
    from aiforge_core.api.routes._chat import _message
    pid = env.parent()
    mine = env.st.create(pid, "what does the retry helper do?", auto=True)
    asked = env.st.create(pid, "what does the cache helper do?")     # the user's own
    stopped = []
    monkeypatch.setattr(_message, "chat_session_stop", lambda sid: stopped.append(sid) or {})
    assert env.st.stop_auto(pid) == 1
    assert stopped == [mine["id"]]
    assert asked["id"] not in stopped


def test_stop_endpoint_stops_router_side_tasks(env, monkeypatch):
    calls = []
    monkeypatch.setattr(env.st, "stop_auto", lambda sid: calls.append(sid) or 1)
    pid = env.parent()
    r = env.client.post(f"/api/chat/sessions/{pid}/stop").json()
    assert calls == [pid] and r["stopped"] is True
