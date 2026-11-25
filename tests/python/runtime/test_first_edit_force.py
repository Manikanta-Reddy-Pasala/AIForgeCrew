"""AIFORGE_CHAT_FORCE_FIRST_EDIT: a turn asked for a change is pushed to start
editing even before its first edit (default off)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from aiforge_core.runtime.chat_agent._turn import _probe_guard as pg


def _st(goal):
    return SimpleNamespace(edits_made=0, probe_edits_seen=0, readonly_mode=False,
                           plan_mode=False, analyze_mode=False, native_on=True,
                           cwd=None, goal=goal)


def _reads(st, n):
    return [pg.note(st, "read_lines", {"path": f"f{i}.py"}) for i in range(n)]


def _greps(st, n):
    return [pg.note(st, "run_command", {"cmd": f"grep -rn x{i} src"}) for i in range(n)]


FIX = "The income figure is wrong. Fix it in the service with a unit test."


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_FORCE_FIRST_EDIT", "1")
    monkeypatch.delenv("AIFORGE_CHAT_PROBE_GUARD", raising=False)
    monkeypatch.delenv("AIFORGE_CHAT_FORCE_WRITE", raising=False)


def test_reads_before_any_edit_get_a_note_then_a_forced_edit(on):
    st = _st(FIX)
    notes = _reads(st, pg.READS_EVERY * 2)
    first = notes[pg.READS_EVERY - 1]
    assert "no change to the files yet" in first and "write the change" in first
    assert "can only edit files" in notes[-1] and st.want_force_write


def test_shell_commands_before_any_edit_arm_the_forced_edit(on):
    st = _st(FIX)
    notes = _greps(st, pg.FORCE_AT)
    assert "can only edit files" in notes[-1] and st.want_force_write


@pytest.mark.parametrize("goal", [
    "How is the income figure computed?",
    "Check the server logs for errors",
    "",
])
def test_a_question_or_ops_request_is_left_alone(on, goal):
    st = _st(goal)
    assert not any(_reads(st, pg.READS_EVERY * 2))
    assert not any("can only edit" in n for n in _greps(st, pg.FORCE_AT))
    assert not getattr(st, "want_force_write", False)


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("AIFORGE_CHAT_FORCE_FIRST_EDIT", raising=False)
    st = _st(FIX)
    assert not any(_reads(st, pg.READS_EVERY * 2))
    assert not any("can only edit" in n for n in _greps(st, pg.FORCE_AT))


def test_a_closed_board_is_not_done_while_a_change_request_changed_nothing(on):
    from aiforge_core.runtime.chat_agent._turn import _done_watch as dw
    st = _st(FIX)
    st.board = {"part-1": {"status": "done", "title": "Explore the code"},
                "part-2": {"status": "done", "title": "Run the tests"}}
    st.board_touched = True
    assert dw.board_done(st) is False
    st.goal = "How is the income figure computed?"     # a question: the rule is out
    st.probe_wants_change = None
    assert pg._coding_turn(st, 0) is False
