"""Shared fixtures: an isolated config dir and a repo with .aiforge/agents."""
from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

# The CLI and the SDK are separate wheels, tested in place (see cli/conftest.py).
for _pkg in ("aiforge_cli", "aiforge_sdk"):
    _src = Path(__file__).resolve().parents[3] / "packages" / _pkg
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    d = tmp_path / "cfg"
    d.mkdir()
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(d))
    monkeypatch.setenv("AIFORGE_JOBS_DB_PATH", str(d / "jobs.db"))
    monkeypatch.delenv("AIFORGE_AGENT_RUNS_DIR", raising=False)
    from aiforge_core.jobs import store
    store.reset_backend_for_tests()
    yield d
    store.reset_backend_for_tests()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / ".aiforge" / "agents").mkdir(parents=True)
    return r


def write_def(repo, name, body: str):
    p = repo / ".aiforge" / "agents" / f"{name}.yaml"
    p.write_text(textwrap.dedent(body))
    return p


def write_evals(repo, name, body: str):
    p = repo / ".aiforge" / "agents" / f"{name}.evals.yaml"
    p.write_text(textwrap.dedent(body))
    return p


ADD_FN = """\
name: add-fn
description: Add a function
instructions: |
  Add a function {{func}} to {{module}}.
inputs:
  func: {type: string, required: true, pattern: '^[a-z_]+$'}
  module: {type: string, default: mathx.py}
tools:
  allow: [file_read, file_write, list_dir, run_command]
limits: {max_minutes: 5, max_steps: 20}
"""


def fake_chat(write: dict | None = None, final: str = "done", events=()):
    """A stand-in for run_chat_agent: writes files, then answers ``final``."""
    calls = []

    def _chat(messages, **kw):
        calls.append({"messages": messages, **kw})
        from pathlib import Path
        for rel, body in (write or {}).items():
            p = Path(kw["cwd"]) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        yield from events
        yield {"type": "tool", "name": "file_write", "args": {}, "result": {"ok": True}}
        yield {"type": "message", "text": final}
        yield {"type": "done"}

    _chat.calls = calls
    return _chat
