"""PhantomToolGuardPlugin — turns a hallucinated tool call into a graceful
observation so one bad function_call can't abort the whole team pipeline."""
from __future__ import annotations

import asyncio

import pytest

from aiforge_core.runtime.tool_error_plugin import PhantomToolGuardPlugin


class _Tool:
    def __init__(self, name):
        self.name = name


def _run(result):
    """Drive a gate whether or not it is a coroutine.

    The graph_pipeline gates are SYNC node functions (ADK calls a node function
    directly and awaits it only when it is awaitable), so most calls return
    their value outright. Tolerant rather than rewritten at every call site: a
    gate that grows a genuine await later must not silently stop being driven.
    """
    if asyncio.iscoroutine(result):
        return asyncio.run(result)
    return result


def _call(error):
    p = PhantomToolGuardPlugin()
    return _run(p.on_tool_error_callback(
        tool=_Tool("list_knowledge_bases"), tool_args={}, tool_context=None,
        error=error))


def test_rescues_tool_not_found():
    # The exact ADK message shape.
    err = ValueError("Tool 'list_knowledge_bases' not found.\nAvailable tools: ")
    out = _call(err)
    assert isinstance(out, dict)
    assert "does not exist" in out["error"]
    assert "list_knowledge_bases" in out["error"]


def test_rescues_not_available_variant():
    out = _call(ValueError("tool is not available"))
    assert isinstance(out, dict)


def test_real_tool_error_propagates():
    # A genuine error from a tool that DID run must NOT be swallowed.
    out = _call(RuntimeError("KeyError: 'path' while writing file"))
    assert out is None


def test_empty_error_propagates():
    out = _call(None)
    assert out is None


def test_plugin_name():
    assert PhantomToolGuardPlugin().name == "phantom_tool_guard"


# ── an alias the guard runs itself still obeys the scope allowlist ─────


class _Ctx:
    def __init__(self, state):
        self.state = state


def _alias(name, args, state, monkeypatch, tmp_path):
    monkeypatch.setenv("AIFORGE_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("AIFORGE_SCOPE_GUARD", "1")
    p = PhantomToolGuardPlugin()
    return _run(p.on_tool_error_callback(
        tool=_Tool(name), tool_args=args, tool_context=_Ctx(state),
        error=ValueError(f"Tool '{name}' not found.")))


@pytest.mark.parametrize("name,args", [
    ("write", {"path": "other/x.py", "content": "x = 1\n"}),
    ("edit", {"path": "other/x.py", "old_text": "a", "new_text": "b"}),
    ("str_replace", {"path": "other/x.py", "old_text": "a", "new_text": "b"}),
    ("patch", {"path": "other/x.py", "old_text": "a", "new_text": "b"}),
])
def test_an_alias_writing_outside_scope_is_refused(name, args, monkeypatch,
                                                   tmp_path):
    """The guard dispatched ``write`` / ``edit`` itself, past the scope
    callback ADK runs for a real tool: an out-of-scope file was written."""
    out = _alias(name, args, {"scope_allowlist_globs": ["src/**"]},
                 monkeypatch, tmp_path)
    assert out["error"] == "scope_violation"
    assert out["blocked_paths"] == ["other/x.py"]
    assert not (tmp_path / "other").exists()


def test_an_alias_writing_inside_scope_runs(monkeypatch, tmp_path):
    out = _alias("write", {"path": "src/x.py", "content": "x = 1\n"},
                 {"scope_allowlist_globs": ["src/**"]}, monkeypatch, tmp_path)
    assert out["ok"] is True, out
    assert (tmp_path / "src" / "x.py").read_text() == "x = 1\n"


def test_a_registered_alias_is_scope_checked_too():
    """With no role filter the aliases ARE registered, so ADK's own scope
    callback sees the name ``write`` — it must know which path it writes."""
    from aiforge_core.runtime import scope_guard
    assert scope_guard._path_from_args("write", {"path": "a.py"}) == ["a.py"]
    assert scope_guard._path_from_args("edit", {"path": "b.py"}) == ["b.py"]
