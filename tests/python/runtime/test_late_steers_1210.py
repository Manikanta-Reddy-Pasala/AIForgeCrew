"""A message typed while the run was ending is not dropped (12-10): it starts
the next turn, or is folded into a run that started first."""
from types import SimpleNamespace

from aiforge_core.runtime import chat_interject, chat_late_steers as late


def test_kept_messages_start_the_next_turn_when_the_run_finishes(monkeypatch):
    started = []
    monkeypatch.setattr(late, "_starter", lambda sid, text, opts: started.append((sid, text, opts["mode"])))
    monkeypatch.setattr(late, "_mode_of", lambda sid: "plan")
    monkeypatch.setattr("aiforge_core.runtime.chat_runs.settle", lambda sid, timeout=0: True)
    assert late.keep(7001, ["also update the README", "  "])
    assert late.keep(7001, ["and bump the version"])
    late._on_finish(7001)
    assert started == [(7001, "also update the README\n\nand bump the version", "plan")]
    late._on_finish(7001)                      # nothing kept twice
    assert len(started) == 1


def test_a_run_already_going_gets_the_message_as_a_steer(monkeypatch):
    monkeypatch.setattr(late, "_starter", lambda *a: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr("aiforge_core.runtime.chat_runs.settle", lambda sid, timeout=0: False)
    chat_interject.set_steerable(7002, True)
    try:
        assert late.deliver(7002, ["use port 8080"])
        assert chat_interject.peek_texts(7002) == ["use port 8080"]
    finally:
        chat_interject.clear(7002)


def test_off_switch_and_no_starter(monkeypatch):
    monkeypatch.setattr(late, "_starter", lambda *a: None)
    monkeypatch.setenv("AIFORGE_CHAT_LATE_AUTOSEND", "0")
    assert not late.keep(7003, ["x"])
    monkeypatch.delenv("AIFORGE_CHAT_LATE_AUTOSEND")
    monkeypatch.setattr(late, "_starter", None)
    assert not late.keep(7003, ["x"])


def test_run_ended_marks_only_a_steerable_run_that_closed():
    chat_interject.clear(7004)
    assert not chat_interject.run_ended(7004)      # never steerable: not "ended"
    chat_interject.set_steerable(7004, True)
    chat_interject.clear(7004)
    assert chat_interject.run_ended(7004)
    chat_interject.set_steerable(7004, True)       # a new run
    assert not chat_interject.run_ended(7004)
    chat_interject.set_steerable(7004, False)      # best-of-N turns it off: not late
    assert not chat_interject.run_ended(7004)


def test_side_message_in_the_closing_window_is_not_a_side_task(monkeypatch):
    from aiforge_core.api.routes._chat import _side_tasks as side
    delivered = []
    monkeypatch.setattr("aiforge_core.runtime.chat_store.get_session", lambda sid: {"id": sid})
    monkeypatch.setattr(side, "_is_running", lambda sid: True)
    monkeypatch.setattr("aiforge_core.runtime.chat_status.is_status_request", lambda t: False)
    monkeypatch.setattr(side, "create", lambda *a, **k: (_ for _ in ()).throw(AssertionError("side task")))
    monkeypatch.setattr(late, "deliver", lambda sid, texts, opts=None: delivered.append((sid, texts)))
    monkeypatch.setattr(late, "_starter", lambda *a: None)
    chat_interject.set_steerable(7005, True)
    chat_interject.clear(7005)                     # the run is saving its answer
    out = side.chat_side_message(7005, SimpleNamespace(content="also add a test", as_="auto",
                                                       mode="simple"))
    assert out["action"] == "steer" and out["queued"] and out["late"]
    import time
    for _ in range(50):
        if delivered:
            break
        time.sleep(0.02)
    assert delivered == [(7005, ["also add a test"])]
