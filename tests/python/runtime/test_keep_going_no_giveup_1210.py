"""Keep going (12-10): the turn did still give up through three exits that
never asked the setting — the stuck wrap-up summary, the done check's spent
send-backs, and the context-full stop."""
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


def test_escalate_skips_the_wrap_up_summary_when_keep_going(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _escalate
    monkeypatch.setattr(_escalate.Policy, "load",
                        classmethod(lambda cls: SimpleNamespace(stuck_escalations=2, reason_steps=0, pause_on_stuck=False,
                                                                stuck_restart=False)))
    st = _st(1210)
    st.stuck_escalations = 2                       # the next trip is past the limit
    out, res = _drain(_escalate.escalate(st, "same step again"))
    assert res == "wrap_up" and out == []
    assert st.wrapping_up is False                 # no "summarise and stop" note
    assert not any("loop guard" in str(m.get("content")) for m in st.convo)


def test_done_check_unfinished_with_spent_send_backs_starts_over(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _done_check, _finish
    monkeypatch.setattr(_done_check, "_applies", lambda *a: True)
    monkeypatch.setattr(_done_check, "verdict", lambda *a, **k: "unfinished")
    monkeypatch.setattr(_done_check, "_measured", lambda st: "")
    monkeypatch.setattr(_finish, "_budget_left", lambda *a, **k: False)
    seen = []
    monkeypatch.setattr(kg, "fresh_start",
                        lambda st, why: (seen.append(why), iter([{"type": "thought", "text": "fresh"}]))[1])
    st = _st(1211)
    out, res = _drain(_done_check.gate(st, {"text": "I could not finish it."}))
    assert res == "continue" and seen and "unfinished" in seen[0]
    kg.set_for(1211, False)                        # setting off: the old ending
    st = _st(1212, on=False)
    out, res = _drain(_done_check.gate(st, {"text": "I could not finish it."}))
    assert res is None


def test_fresh_start_names_failed_tries_and_refills_send_backs(monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _escalate
    monkeypatch.setattr(_escalate, "restart_with_handoff", lambda st: True)
    st = _st(1213)
    st.done_check_nudges_total = 6
    st.finish_sb = 2
    _drain(kg.fresh_start(st, "used its time budget"))
    _drain(kg.fresh_start(st, "got stuck (same compile error)"))
    note = st.convo[-1]["content"]
    assert "already tried and failed" in note and "same compile error" in note
    assert "time budget" in note
    assert st.done_check_nudges_total == 0 and st.finish_sb == 0
