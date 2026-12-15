"""A side task does real work: never Plan's read-only 8-step turn by accident,
the parent's Keep going carries over, and a capped stop names the cap that
applied (live 12-15: "(stopped: used up Quick mode's 8-step budget …)" on a
side task with Quick off; its "create a config file" siblings failed)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("AIFORGE_CHAT_DB_PATH", str(tmp_path / "cfg" / "chat.db"))
    from aiforge_core.runtime import chat_store
    chat_store.reset_backend_for_tests()
    yield chat_store
    chat_store.reset_backend_for_tests()


def test_side_task_inherits_keep_going_and_is_never_quick(store, monkeypatch):
    from aiforge_core.api.routes._chat import _message, _side_tasks
    from aiforge_core.runtime import chat_keep_going
    parent = store.create_session("main", ".")
    store.add_message(parent["id"], "user", "port the scanner to C++")
    chat_keep_going.set_for(parent["id"], True)
    sent = []
    monkeypatch.setattr(_message, "chat_session_message",
                        lambda sid, body: sent.append((sid, body)))
    child = store.create_session("side", parent.get("cwd") or ".")
    child["task"] = {"prompt": "Create a config file config.json", "mode": "simple"}
    monkeypatch.setattr(_side_tasks, "_set_task", lambda *a, **k: None)
    _side_tasks._start(child, parent)
    assert sent, "the side task did not start"
    body = sent[0][1]
    assert body.quick is False and body.persist is True and body.mode == "simple"


def test_is_side_task(store):
    from aiforge_core.api.routes._chat._producer import _is_side_task
    parent = store.create_session("main", ".")
    child = store.create_session("side", ".")
    assert not _is_side_task(parent["id"]) and not _is_side_task(child["id"])
    store.set_session_task(child["id"], parent["id"], {"prompt": "x", "mode": "plan"})
    assert _is_side_task(child["id"])


def test_plan_cap_stop_names_plan_not_quick():
    from aiforge_core.runtime.chat_agent._turn._limits import _cap_stop_reason
    plan = SimpleNamespace(caller_cap=8, safety=8, plan_mode=True, unattended=False)
    quick = SimpleNamespace(caller_cap=6, safety=6, plan_mode=False, unattended=False)
    assert "Plan mode's 8-step" in _cap_stop_reason(plan)
    assert "Quick" not in _cap_stop_reason(plan)
    assert "Quick mode's 6-step" in _cap_stop_reason(quick)
