"""After Stop the parallel stream must wait (bounded) for the runner thread's
end sentinel before reporting, so the report reads the real result."""
from __future__ import annotations

import queue
import threading
import time

from aiforge_core.runtime.parallel_subtasks import _stream as st


def test_the_wait_consumes_events_up_to_the_sentinel():
    q: queue.Queue = queue.Queue()
    for item in ({"type": "subtask_update"}, {"type": "tool"}, None):
        q.put(item)
    seen: dict = {}
    assert st._await_runner_end(q, seen, 2.0) is True
    assert seen["end"] is True
    assert q.empty()


def test_the_wait_waits_for_a_runner_still_settling():
    q: queue.Queue = queue.Queue()
    result: dict = {}

    def _late():
        time.sleep(0.2)
        result["agg"] = {"done": 2}
        q.put(None)
    threading.Thread(target=_late, daemon=True).start()
    assert st._await_runner_end(q, {}, 5.0) is True
    assert result["agg"] == {"done": 2}


def test_the_wait_is_bounded():
    q: queue.Queue = queue.Queue()
    t0 = time.monotonic()
    assert st._await_runner_end(q, {}, 0.2) is False
    assert time.monotonic() - t0 < 2.0


def test_a_sentinel_already_read_by_the_drain_is_not_waited_for_again(monkeypatch):
    monkeypatch.setattr(st, "_steering_drain", lambda *a: iter(()))
    q: queue.Queue = queue.Queue()
    q.put({"type": "a"})
    q.put(None)
    seen: dict = {}
    list(st._drain_run(q, None, [], "/cwd", lambda: False, seen))
    assert seen.get("end") is True
    assert st._await_runner_end(q, seen, 0.1) is True
