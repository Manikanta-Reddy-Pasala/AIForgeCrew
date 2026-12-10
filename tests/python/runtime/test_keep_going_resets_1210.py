"""Keep going (12-10, review): exits and counters a fresh start missed — the
time budget stop with extensions left, the done check's per-turn calls, the
stuck-trip count on a task that moves on, the per-command lifetime ceiling,
and the failed attempt recorded twice."""
import collections
import time
from types import SimpleNamespace

from aiforge_core.runtime import chat_keep_going as kg


def _drain(gen):
    out = []
    try:
        while True:
            out.append(next(gen))
    except StopIteration as e:
        return out, e.value


def _st(sid, on=True):
    st = SimpleNamespace(convo=[{"role": "system", "content": "sys"},
                                {"role": "user", "content": "do the task"}],
                         cwd="/nonexistent", stuck_escalations=0, wrapping_up=False,
                         role="chat", goal="do the task", steers=[], session_id=sid)
    kg.set_for(sid, on)
    kg.start(st, sid)
    return st


def _policy(monkeypatch, mod, limit=3):
    monkeypatch.setattr(mod.Policy, "load", classmethod(lambda cls: SimpleNamespace(
        stuck_escalations=limit, reason_steps=0, pause_on_stuck=False,
        stuck_restart=False, backstop=30)))


# 1 ─ the time budget with extensions left but no new progress

def _deadline_st(sid, on):
    st = _st(sid, on)
    st.turn_deadline = time.monotonic() - 1
    st.turn_budget_s = 1000
    st.extensions_used, st.ext_budget = 0, 2
    return st


def test_out_of_time_without_progress_starts_over_when_keep_going(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _limits as L
    monkeypatch.setattr(L, "_may_extend", lambda st, n: False)
    seen = []
    monkeypatch.setattr(kg, "fresh_start",
                        lambda st, why: (seen.append(why), iter([{"type": "thought"}]))[1])
    st = _deadline_st(1301, on=True)
    out, sig = _drain(L._deadline_guard(st, 5))
    assert sig is None and seen == ["used its time budget without new progress"]
    assert st.turn_deadline > time.monotonic() + 900       # a new time slice
    assert not any(e.get("type") == "done" for e in out)


def test_out_of_time_without_progress_still_stops_when_off(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _best_state
    from aiforge_core.runtime.chat_agent._turn import _limits as L
    monkeypatch.setattr(L, "_may_extend", lambda st, n: False)
    monkeypatch.setattr(L, "_fire_stop", lambda *a: None)
    monkeypatch.setattr(_best_state, "restore_if_worse", lambda st: iter(()))
    st = _deadline_st(1302, on=False)
    out, sig = _drain(L._deadline_guard(st, 5))
    assert sig == "return" and out[-1]["type"] == "done"


# 2 ─ the done check's per-turn calls

def test_fresh_start_gives_the_done_check_its_calls_back(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _done_check, _escalate
    monkeypatch.setattr(_escalate, "restart_with_handoff", lambda st: True)
    st = _st(1303)
    st.done_check_calls = _done_check._CALLS_PER_TURN
    _drain(kg.fresh_start(st, "used its step budget"))
    assert st.done_check_calls == 0


# 3 ─ stuck trips start counting again after real progress

def test_trips_count_from_zero_after_a_board_item_is_done(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _escalate
    _policy(monkeypatch, _escalate)
    monkeypatch.setenv("AIFORGE_CHAT_STUCK_CONDENSE", "0")
    st = _st(1304, on=False)
    st.board = {"a": {"status": "in_progress"}, "b": {"status": "pending"}}
    _drain(_escalate.escalate(st, "the same step again."))
    _drain(_escalate.escalate(st, "the same step again."))
    assert st.stuck_escalations == 2
    st.board["a"]["status"] = "done"
    _drain(_escalate.escalate(st, "the same step again."))
    assert st.stuck_escalations == 1
    _drain(_escalate.escalate(st, "the same step again."))
    assert st.stuck_escalations == 2                      # no new progress: it grows


def test_trips_count_from_zero_after_the_best_test_result_improves(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _escalate
    _policy(monkeypatch, _escalate)
    monkeypatch.setenv("AIFORGE_CHAT_STUCK_CONDENSE", "0")
    st = _st(1305, on=False)
    st.best_fails = 5
    _drain(_escalate.escalate(st, "the same step again."))
    _drain(_escalate.escalate(st, "the same step again."))
    assert st.stuck_escalations == 2
    st.best_fails = 3
    _drain(_escalate.escalate(st, "the same step again."))
    assert st.stuck_escalations == 1


def test_a_run_without_progress_still_reaches_the_limit(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _escalate
    _policy(monkeypatch, _escalate, limit=2)
    monkeypatch.setenv("AIFORGE_CHAT_STUCK_CONDENSE", "0")
    st = _st(1306, on=False)
    st.best_fails = 4
    res = [_drain(_escalate.escalate(st, "the same step again."))[1] for _ in range(4)]
    assert res[-1] == "wrap_up" and st.wrapping_up is True


# 4 + 5 ─ fresh start clears the per-command counts, even when the restart fails

def test_fresh_start_clears_the_lifetime_ceiling_even_if_the_restart_fails(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _escalate, _progress
    monkeypatch.setattr(_escalate, "restart_with_handoff", lambda st: False)
    monkeypatch.setattr(_escalate, "_condense", lambda st: None)
    st = _st(1307)
    sig = _progress._short("pytest -q tests/test_x.py")
    backstop = _progress.Policy.load().backstop
    st.strikes = collections.OrderedDict({f"{sig}@fp": 2})
    st.backstop = collections.OrderedDict({sig: backstop})
    st.lifetime = collections.OrderedDict({sig: 3 * backstop})
    st.lifetime_forgiven = collections.OrderedDict({sig: True})
    st.recent_calls = collections.deque([1, 2], maxlen=6)
    st.identical_run = ("x", 3)
    st.stuck_escalations = 7
    assert _progress._over(st, sig, False)
    _drain(kg.fresh_start(st, "got stuck"))
    assert not _progress._over(st, sig, False)
    assert not st.strikes and not st.lifetime_forgiven and not st.recent_calls
    assert st.identical_run is None and st.stuck_escalations == 0


def test_keep_going_trip_records_the_failed_attempt_once(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _escalate
    _policy(monkeypatch, _escalate, limit=2)
    monkeypatch.setattr(_escalate, "restart_with_handoff", lambda st: True)
    st = _st(1308)
    st.convo.append({"role": "assistant", "content": "I ran the build again."})
    st.stuck_escalations = 2
    out, res = _drain(_escalate.escalate(st, "the same step again."))
    assert res == "wrap_up"
    assert not getattr(st, "failed_approaches", [])      # the fresh start records it
    _drain(kg.fresh_start(st, "got stuck (the same step again)"))
    assert len(st.failed_approaches) == 1
