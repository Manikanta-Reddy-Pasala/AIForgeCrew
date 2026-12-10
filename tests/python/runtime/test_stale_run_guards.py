"""A run whose claim was lost (ticket cancelled / re-queued / taken over) must
not write a PR or a final status, and a run that failed before its worktree
existed must not "rescue" the runner's default repo."""
from __future__ import annotations

import threading
import types as pytypes

import pytest

from aiforge_core.runtime.adk_runner import _orchestrate as orc


def _ticket(**kw):
    base = {"id": 1, "identifier": "T-1", "title": "Fix it", "body": "details",
            "project": "app", "metadata": {}, "route": "code"}
    base.update(kw)
    return pytypes.SimpleNamespace(**base)


def _lost(is_set: bool) -> threading.Event:
    ev = threading.Event()
    if is_set:
        ev.set()
    return ev


@pytest.fixture
def run(monkeypatch):
    got = {"pr": 0, "status": []}
    monkeypatch.setattr(orc.memory_block, "fetch", lambda t: "")
    monkeypatch.setattr(orc, "_build_prompt", lambda t, m: "p")
    monkeypatch.setattr(orc, "_ticket_force_provider", lambda t: None)
    monkeypatch.setattr(orc, "set_force_provider", lambda p: None)
    monkeypatch.setattr(orc, "_arm_deploy_env", lambda t: None)
    monkeypatch.setattr(orc, "should_skip_researcher", lambda a, b: (True, "x"))

    async def _pipe(*a, **k):
        return {}
    monkeypatch.setattr(orc, "_run_pipeline", _pipe)
    monkeypatch.setattr(orc, "_initial_verdict", lambda t, s: pytypes.SimpleNamespace(
        outcome="pass", status="done", reason="ok"))
    monkeypatch.setattr(orc, "_enhancer_block_reason", lambda s: None)
    monkeypatch.setattr(orc, "_record_verdict_event", lambda *a: None)

    def _pr(t):
        got["pr"] += 1
        return {}
    monkeypatch.setattr(orc, "commit_push_open_pr", _pr)
    monkeypatch.setattr(orc, "_apply_pr_demotions", lambda *a: None)
    monkeypatch.setattr(orc, "_live_verify", lambda *a: None)
    monkeypatch.setattr(orc, "_status_metadata", lambda *a: {})
    monkeypatch.setattr(orc, "_grade_ci", lambda m: None)
    monkeypatch.setattr(orc, "_review_pr_meta", lambda t, m: None)
    monkeypatch.setattr(orc, "_validator_out", lambda s: None)
    monkeypatch.setattr(orc.tickets_mod, "update_status",
                        lambda tid, st, **k: got["status"].append(st))
    return got


def test_a_lost_claim_writes_no_pr_and_no_status(run, monkeypatch):
    orc._run_ticket(_ticket(), "/wt", _lost(True))
    assert run["pr"] == 0
    assert run["status"] == []


def test_a_live_claim_still_opens_the_pr_and_writes_status(run, monkeypatch):
    orc._run_ticket(_ticket(), "/wt", _lost(False))
    assert run["pr"] == 1
    assert run["status"] == ["done"]


@pytest.fixture
def claimed(monkeypatch):
    got = {"status": [], "rescued": 0}
    monkeypatch.setattr(orc, "_clarify_parked", lambda t, *a: False)
    monkeypatch.setattr(orc, "_probe_local_lm", lambda t: None)
    monkeypatch.setattr(orc, "_route_project", lambda t: None)
    monkeypatch.setattr(orc, "_log_run_failure", lambda t, e: None)
    monkeypatch.setattr(orc, "set_force_provider", lambda p: None)
    monkeypatch.setattr(orc, "_restore_env", lambda env: None)

    def _rescue(t):
        got["rescued"] += 1
        return {}
    monkeypatch.setattr(orc, "_rescue_partial_work", _rescue)
    monkeypatch.setattr(orc.tickets_mod, "update_status",
                        lambda tid, st, **k: got["status"].append(st))
    return got


def test_a_workspace_setup_crash_rescues_nothing(claimed, monkeypatch):
    monkeypatch.setattr(orc, "_setup_ticket_workspace",
                        lambda t: (_ for _ in ()).throw(RuntimeError("clone failed")))
    orc._run_claimed_ticket(_ticket())
    assert claimed["rescued"] == 0
    assert claimed["status"] == ["blocked"]


def test_a_crash_after_setup_still_rescues(claimed, monkeypatch):
    monkeypatch.setattr(orc, "_setup_ticket_workspace", lambda t: ("/wt", None))
    monkeypatch.setattr(orc, "_prepare_worktree", lambda t, w: None)
    monkeypatch.setattr(orc, "_run_ticket",
                        lambda t, w, *a: (_ for _ in ()).throw(RuntimeError("adk")))
    orc._run_claimed_ticket(_ticket())
    assert claimed["rescued"] == 1
    assert claimed["status"] == ["blocked"]


def test_a_crash_after_the_claim_was_lost_writes_nothing(claimed, monkeypatch):
    monkeypatch.setattr(orc, "_setup_ticket_workspace", lambda t: ("/wt", None))
    monkeypatch.setattr(orc, "_prepare_worktree", lambda t, w: None)
    monkeypatch.setattr(orc, "_run_ticket",
                        lambda t, w, *a: (_ for _ in ()).throw(RuntimeError("adk")))
    orc._run_claimed_ticket(_ticket(), lost=_lost(True))
    assert claimed["rescued"] == 0
    assert claimed["status"] == []


# ─── clarify gate ──────────────────────────────────────────────────────


def test_clarify_marks_clarified_without_touching_status(monkeypatch):
    from aiforge_core.runtime import clarify as cl
    seen = {"status": [], "patch": []}
    monkeypatch.setattr(cl.tickets_mod, "update_status",
                        lambda *a, **k: seen["status"].append(a))
    monkeypatch.setattr(cl.tickets_mod, "patch_fields",
                        lambda tid, **k: seen["patch"].append(k))
    monkeypatch.setattr(cl, "_ambiguous_candidates", lambda t: [])
    monkeypatch.setattr(cl, "_ask_llm", lambda t, a=None: [])
    t = _ticket(body="vague", metadata={"interactive": True})
    assert cl.maybe_clarify(t) is False
    assert seen["status"] == []
    assert seen["patch"] == [{"metadata_patch": {"clarified": True}}]


def test_clarify_writes_nothing_once_the_claim_is_lost(monkeypatch):
    from aiforge_core.runtime import clarify as cl
    seen = []
    monkeypatch.setattr(cl.tickets_mod, "update_status",
                        lambda *a, **k: seen.append(a))
    monkeypatch.setattr(cl.tickets_mod, "patch_fields",
                        lambda *a, **k: seen.append(a))
    monkeypatch.setattr(cl.tickets_mod, "add_event", lambda *a, **k: seen.append(a))
    monkeypatch.setattr(cl, "_ambiguous_candidates", lambda t: [])
    monkeypatch.setattr(cl, "_ask_llm", lambda t, a=None: ["Which file?"])
    t = _ticket(body="vague", metadata={"interactive": True})
    assert cl.maybe_clarify(t, lost=_lost(True)) is True
    assert seen == []
