"""bash fallback (no tmux) with an explicit ``timeout``: real processes.

It used to read the command through pipes. ``_run_cancellable`` never read
them while it polled, so a command printing more than a pipe holds (~64 KB)
blocked on write until the timeout killed it; and ``subprocess.run(...,
timeout=)`` drained the pipes again after the kill, which hung while a
grandchild still held them. Both paths now spool to files in their own
process group (``doer_tools._shell_run.run_to_completion``).
"""
import sys
import time

import pytest

from aiforge_core.runtime import chat_cancel
from aiforge_core.runtime.tools import bash as B


@pytest.fixture
def repo_root(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_REPO_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(params=["chat", "plain"])
def mode(request, monkeypatch):
    """The cancellable path (a chat run is active) and the plain one."""
    if request.param == "chat":
        monkeypatch.setattr(chat_cancel, "active", lambda: "sid-1")
        monkeypatch.setattr(chat_cancel, "is_cancelled", lambda _s: False)
        monkeypatch.setattr(chat_cancel, "track_pgid", lambda *a, **k: None)
    else:
        monkeypatch.setattr(chat_cancel, "active", lambda: None)
    return request.param


def test_more_output_than_a_pipe_holds_does_not_block(repo_root, mode):
    cmd = f"{sys.executable} -c \"print('y' * 300000); print('THE END')\""
    began = time.monotonic()
    res = B._fallback_run(cmd, 30)
    assert time.monotonic() - began < 20, "blocked on a full pipe"
    assert res["ok"] is True, res
    assert res["truncated"] is True
    assert "THE END" in res["stdout"], "the tail is kept"


def test_a_timeout_returns_even_with_a_grandchild_holding_the_output(
        repo_root, mode):
    began = time.monotonic()
    res = B._fallback_run("echo started; (sleep 60 &) ; sleep 60", 2)
    assert time.monotonic() - began < 20, "hung draining after the timeout"
    assert res["ok"] is False
    assert res["error"] == "timeout"
    assert "started" in res["stdout"]


def test_normal_fast_command_unaffected(repo_root, mode):
    res = B._fallback_run("echo hello", 5)
    assert res["ok"] is True
    assert res["stdout"].strip() == "hello"
    assert res["truncated"] is False
