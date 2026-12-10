"""A script job's next firing must not overlap a run still going: it is
skipped, the live run keeps its claim (token), and a finishing worker drops
only its OWN stop Event / process groups."""
from __future__ import annotations

import threading
import time

import pytest

from aiforge_core.jobs import scheduler, store


def _wait(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return bool(cond())


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("AIFORGE_JOBS_DB_PATH", str(tmp_path / "jobs.db"))
    store._BACKEND = None
    for d in (scheduler._STOP, scheduler._PROCS, scheduler._SESSION_AGENT):
        d.clear()
    scheduler._RUNNING.clear()
    monkeypatch.setattr("aiforge_core.jobs.outcome.post", lambda *a, **k: None)
    yield tmp_path
    for d in (scheduler._STOP, scheduler._PROCS, scheduler._SESSION_AGENT):
        d.clear()
    scheduler._RUNNING.clear()
    store._BACKEND = None


def test_a_second_firing_while_a_script_runs_is_skipped(isolated, monkeypatch):
    started, go = threading.Event(), threading.Event()
    calls = []

    def _slow(path, on_start=None):
        calls.append(path)
        if on_start is not None:
            class _P:
                pid = 4242
            on_start(_P())
        started.set()
        go.wait(5)
        return {"ok": True}

    monkeypatch.setattr("aiforge_core.jobs.scripts.run_script", _slow)
    monkeypatch.setattr("aiforge_core.runtime.proc_signals.stop_group",
                        lambda *a, **k: None)
    job = store.create(
        name="slow", cron="* * * * *", ticket_title="t", ticket_body="b",
        next_run_at="2020-01-01T09:00:00", kind="script", script_path="/x.sh")
    from datetime import datetime
    assert scheduler.fire(job, now=datetime(2020, 1, 1, 9, 0, 1)) is True
    assert _wait(started.is_set)
    live_token = store.get(job["id"])["run_token"]
    first_ev = scheduler._STOP[job["id"]]

    due = store.get(job["id"])
    assert scheduler.fire(due, now=datetime(2020, 1, 1, 9, 1, 1)) is False
    row = store.get(job["id"])
    # the live run keeps its claim — a restart would not run it twice and its
    # outcome is still recorded
    assert row["run_status"] == "running"
    assert row["run_token"] == live_token
    assert len(calls) == 1
    # its stop handles are intact
    assert scheduler._STOP[job["id"]] is first_ev
    assert 4242 in scheduler._PROCS[job["id"]]

    go.set()
    assert _wait(lambda: not scheduler.is_running(job["id"]))
    assert _wait(lambda: store.get(job["id"])["run_status"] is None)


def test_a_finishing_worker_leaves_a_later_runs_handles(isolated):
    ev_old = threading.Event()
    ev_new = threading.Event()
    scheduler._STOP[7] = ev_new
    scheduler._PROCS[7] = {111, 222}
    scheduler._RUNNING.add(7)
    scheduler._release(7, ev_old, (111,))
    assert scheduler._STOP[7] is ev_new            # not the old worker's
    assert scheduler._PROCS[7] == {222}             # only its own pid went
    scheduler._release(7, ev_new, (222,))
    assert 7 not in scheduler._STOP
    assert 7 not in scheduler._PROCS
