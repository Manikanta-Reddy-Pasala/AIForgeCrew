"""An alias dispatched by the phantom-tool guard passes the approval gate
for the real tool it runs, as that tool's own before-tool callback would."""
import asyncio

from aiforge_core.runtime import tool_error_plugin as P
from aiforge_core.runtime import tool_gate
from aiforge_core.runtime.doer_tools import _tools


class _Tool:
    def __init__(self, name):
        self.name = name


def _call(name, args):
    return asyncio.run(P.PhantomToolGuardPlugin().on_tool_error_callback(
        tool=_Tool(name), tool_args=args, tool_context=None,
        error=ValueError(f"Tool '{name}' not found.")))


def test_alias_targets():
    assert _tools.alias_target("commit") == "git_commit"
    assert _tools.alias_target("shell") == "run_shell"
    assert _tools.alias_target("todo_write") is None
    assert _tools.alias_target("nope") is None


def test_denied_by_gate_never_runs(monkeypatch):
    seen, ran = [], []

    async def deny(name, args):
        seen.append(name)
        return {"ok": False, "blocked": "policy", "error": "denied"}
    monkeypatch.setattr(tool_gate, "_gate", deny)
    monkeypatch.setattr(_tools, "call_alias", lambda n, a: ran.append(n) or {"ok": True})
    out = _call("commit", {"message": "x"})
    assert out["blocked"] == "policy" and seen == ["git_commit"] and ran == []


def test_allowed_by_gate_runs(monkeypatch):
    async def allow(name, args):
        return None
    monkeypatch.setattr(tool_gate, "_gate", allow)
    monkeypatch.setattr(_tools, "call_alias", lambda n, a: {"ok": True, "ran": n})
    assert _call("shell", {"cmd": "ls"}) == {"ok": True, "ran": "shell"}


def test_gate_off_switch(monkeypatch):
    monkeypatch.setenv("AIFORGE_TOOL_GATE", "0")

    async def boom(name, args):
        raise AssertionError("gate must not run")
    monkeypatch.setattr(tool_gate, "_gate", boom)
    monkeypatch.setattr(_tools, "call_alias", lambda n, a: {"ok": True})
    assert _call("commit", {"message": "x"}) == {"ok": True}
