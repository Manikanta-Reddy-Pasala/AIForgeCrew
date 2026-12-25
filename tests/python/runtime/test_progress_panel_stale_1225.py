"""The progress panel shows what is relevant now: finished goals close, side
tasks the chat has moved past go, work the user replaced leaves the list."""
from __future__ import annotations

import json
import time

import pytest

from aiforge_core.api.routes._chat import _turn_events
from aiforge_core.runtime import chat_goals as G


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CHAT_GOALS", "1")
    monkeypatch.setenv("AIFORGE_CHAT_WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(G, "_temporary", lambda sid: False)
    for s in (G._MEM, G._PASSED, G._ENDED_PASSED, G._SESSION_LOCKS):
        s.clear()


def _model(monkeypatch, goals, now=(), current="", question=""):
    seen = []

    def ask(role, user, sid):
        seen.append(user)
        return json.dumps({"goals": goals, "now": list(now), "current": current,
                           "question": question})
    monkeypatch.setattr(G, "_ask", ask)
    return seen


def _open_goal(text="add coupon codes to checkout"):
    G.on_message(7, text, turn=1)
    G.finish_turn(7, completed=False)


def _status():
    return {g["id"]: g["status"] for g in G.goals(7)["goals"]}


# ── goals ───────────────────────────────────────────────────────────────────

def test_an_open_goal_the_user_says_is_finished_closes(monkeypatch):
    _open_goal()
    _model(monkeypatch, [{"id": "g1", "status": "done", "text": "add coupon codes to checkout"}])
    out = G.on_message(7, "that works now, thanks", turn=2)
    assert _status() == {"g1": "done"}
    assert out["question"] == "" and any(c.startswith("finished g1") for c in out["changes"])
    assert G.goals(7)["goals"][0]["closed_turn"] == 2


def test_closing_it_does_not_make_the_message_a_goal(monkeypatch):
    _open_goal()
    _model(monkeypatch, [{"id": "g1", "status": "done", "text": "add coupon codes to checkout"}],
           current="add coupon codes to checkout")
    G.on_message(7, "that works now, thanks", turn=2)
    assert _status() == {"g1": "done"} and G.goals(7)["now"] == []


def test_a_finished_goal_closes_when_the_user_moves_on(monkeypatch):
    _open_goal()
    _model(monkeypatch, [{"id": "g1", "status": "done", "text": "add coupon codes to checkout"},
                         {"id": None, "status": "open", "text": "write the API docs"}],
           now=["new"], current="write the API docs")
    G.on_message(7, "now write the API docs", turn=2)
    assert _status() == {"g1": "done", "g2": "open"} and G.goals(7)["now"] == ["g2"]


def test_a_goal_still_worked_on_is_not_closed_by_the_reply(monkeypatch):
    _open_goal()
    _model(monkeypatch, [{"id": "g1", "status": "done", "text": "add coupon codes to checkout"}],
           now=["g1"], current="add coupon codes to checkout")
    G.on_message(7, "check the coupons again", turn=2)
    assert _status() == {"g1": "open"}


def test_mid_run_the_goal_in_hand_is_never_closed_by_a_message(monkeypatch):
    G.on_message(7, "add coupon codes to checkout", turn=1)
    _model(monkeypatch, [{"id": "g1", "status": "done", "text": "add coupon codes to checkout"}])
    G.on_message(7, "looks good so far", mid_run=True, turn=1)
    assert _status() == {"g1": "open"} and G.goals(7)["now"] == ["g1"]


def test_the_tracker_sees_how_the_last_answer_ended(monkeypatch):
    _open_goal()
    seen = _model(monkeypatch, [])
    G.on_message(7, "now the docs", turn=2, said="x " * 2000 + "Not done from the task list: expiry")
    assert "Not done from the task list: expiry" in seen[0]


def test_edit_and_resend_reopens_a_goal_the_message_closed(monkeypatch):
    _open_goal()
    _model(monkeypatch, [{"id": "g1", "status": "done", "text": "add coupon codes to checkout"}])
    G.on_message(7, "that works now", turn=2)
    G.drop_after_turn(7, 1)
    assert _status() == {"g1": "open"}


def test_a_side_tasks_goal_is_its_task_not_the_other_chats_messages():
    G.on_message(7, "This is a SIDE TASK started from another chat that is still working on "
                 "its own request. Its recent messages:\nuser: build the login page"
                 "\n\nThe side task:\nlist the open ports", turn=1)
    assert G.goals(7)["goals"][0]["text"] == "list the open ports"


def _close(monkeypatch, final, rows=()):
    G.on_message(7, "add coupon codes to checkout", turn=1)

    class Cancel:
        is_cancelled = staticmethod(lambda sid: False)
    _turn_events._close_goals({"final_text": final, "subtasks": list(rows)}, 7, Cancel)
    return _status()["g1"]


def test_an_answer_that_says_it_is_not_finished_leaves_the_goal_open(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn._done_check import UNFINISHED_HEAD
    assert _close(monkeypatch, f"Did a part.\n\n_{UNFINISHED_HEAD} this answer does not look "
                  "finished_") == "open"


def test_a_finished_answer_closes_the_goal(monkeypatch):
    assert _close(monkeypatch, "All done.") == "done"


@pytest.mark.parametrize("turn,parked", [(1, True), (3, False)])
def test_the_panel_is_told_which_open_goals_are_of_earlier_messages(turn, parked):
    data = {**G._empty(), "goals": [{"id": "g1", "text": "a", "status": "open", "turn": turn}]}
    assert G.parked(data, 3) == ({"g1"} if parked else set())
    data["now"] = ["g1"]
    assert G.parked(data, 3) == set()


def test_a_goal_changed_this_turn_is_not_parked():
    data = {**G._empty(), "goals": [{"id": "g1", "text": "a", "status": "open", "turn": 1,
                                     "updates": [{"text": "b", "turn": 3}]}]}
    assert G.parked(data, 3) == set()


@pytest.mark.parametrize("said", ["ok and what does the discount function do?",
                                  "what time zone does the server use?"])
def test_a_plain_question_makes_no_goal_and_is_not_met_with_one(monkeypatch, said):
    _open_goal()
    _model(monkeypatch, [{"id": "g1", "status": "open", "text": "add coupon codes to checkout"}],
           current="coupon code exists but three expiry tests fail", question="Is it about g1?")
    out = G.on_message(7, said, turn=2)
    assert out["question"] == "" and _status() == {"g1": "open"} and G.goals(7)["now"] == []


@pytest.mark.parametrize("said,info", [
    ("can you rename it?", False), ("what about the other one?", False),
    ("why does it fail? fix it", False), ("what is left; also add a test?", False),
    ("how does it work?", True)])
def test_work_asked_for_as_a_question_is_still_work(said, info):
    assert G._asks_info(said) is info


# ── task list ───────────────────────────────────────────────────────────────

def test_finished_work_the_user_replaced_leaves_the_list():
    from aiforge_core.runtime.chat_agent._turn import _plan_llm
    board = {"part-1": {"title": "store it in mysql", "status": "done", "from_request": True},
             "part-2": {"title": "add the tests", "status": "done", "from_request": True}}
    new, changes = _plan_llm._merged(board, [
        {"id": "part-1", "title": "store it in mysql", "status": "skipped"},
        {"id": None, "title": "store it in postgres", "status": "pending"},
        {"id": "part-2", "title": "add the tests", "status": "done"}])
    assert "part-1" not in new and new["part-2"]["status"] == "done"
    assert any(c.startswith("removed part-1") for c in changes)


def test_a_target_item_is_not_taken_off_by_the_reviser_once_passed():
    from aiforge_core.runtime.chat_agent._turn import _plan_llm
    board = {"t": {"title": "match out.json", "status": "done", "enforced": True}}
    new, _ = _plan_llm._merged(board, [{"id": "t", "title": "match out.json", "status": "skipped"}])
    assert "t" in new


# ── side tasks ──────────────────────────────────────────────────────────────

@pytest.fixture
def chat(monkeypatch, tmp_path):
    from aiforge_core.runtime import chat_store
    monkeypatch.setenv("AIFORGE_CHAT_DB_PATH", str(tmp_path / "chat.db"))
    chat_store.reset_backend_for_tests()
    yield chat_store
    chat_store.reset_backend_for_tests()


def test_a_finished_side_task_goes_once_the_user_writes_again(chat):
    from aiforge_core.runtime import chat_background as CB
    pid = chat.create_session("main", "/tmp")["id"]
    chat.add_message(pid, "user", "go", [], mode="simple")
    for title, task in (("old", {"state": "done", "ended": time.time() + 1, "posted": True}),
                        ("wait", {"state": "done", "ended": time.time() + 1, "posted": False}),
                        ("busy", {"state": "running", "started": time.time()})):
        kid = chat.create_session(title, "/tmp")
        chat.set_session_task(kid["id"], pid, task)
    names = lambda: {r["title"] for r in CB.items(pid) if r["kind"] == "side_task"}  # noqa: E731
    assert names() == {"old", "wait", "busy"}
    time.sleep(1.2)
    chat.add_message(pid, "user", "next thing", [], mode="simple")
    assert names() == {"wait", "busy"}       # its answer not shown yet: it stays
