"""Review fixes in the chat agent (12-10): ARGS_JSON read to the end of its
object (not the last brace in the text), condense facts that survive odd
args, and a context overflow on the native path left to the turn loop."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from aiforge_core.runtime.chat_agent import _native
from aiforge_core.runtime.chat_agent._context import _aging as A
from aiforge_core.runtime.chat_agent._context import _compaction as C
from aiforge_core.runtime.chat_agent._shell import search_args_json

_WITH_PROSE = ('ACTION: file_read\nARGS_JSON: {"path": "a.py"}\n'
               'THOUGHT: then fix `def f(): return {"k": 1}` in it')


# ── 5. shared ARGS_JSON reader ──────────────────────────────────────────────

def test_args_end_at_their_object_not_at_a_later_brace():
    ma = search_args_json(_WITH_PROSE)
    assert ma is not None and ma.args == {"path": "a.py"}
    assert ma.group(1) == '{"path": "a.py"}'
    assert _WITH_PROSE[ma.start(1):ma.end(1)] == ma.group(1)


def test_no_marker_or_broken_json_is_none():
    assert search_args_json("ACTION: x") is None
    assert search_args_json('ARGS_JSON: {"path": ') is None
    assert search_args_json(None) is None


def test_read_signature_with_thought_prose_after_the_args():
    assert A._read_sig({"content": _WITH_PROSE}) == 'file_read|{"path": "a.py"}'


def test_compaction_facts_with_thought_prose_after_the_args():
    edited, read, _ = C._middle_facts([{"role": "assistant", "content": _WITH_PROSE}])
    assert read == ["a.py"] and edited == []


# ── 6. odd `paths` / `edits` never stop a condense ──────────────────────────

def _call(tool, **args):
    return {"role": "assistant",
            "content": f"ACTION: {tool}\nARGS_JSON: {json.dumps(args)}"}


@pytest.mark.parametrize("bad", [{"paths": 7}, {"paths": "a.py"},
                                 {"edits": 3}, {"edits": "x"}, {"paths": None}])
def test_non_list_paths_or_edits_are_skipped(bad):
    middle = [_call("file_read", path="ok.py", **bad),
              _call("file_read", path="later.py")]
    _, read, _ = C._middle_facts(middle)
    assert read == ["ok.py", "later.py"]


def test_a_failure_mid_walk_keeps_the_facts_already_found(monkeypatch):
    middle = [_call("file_read", path="first.py"), "not a message",
              _call("file_read", path="second.py")]
    calls = {"n": 0}
    real = C._arg_paths

    def flaky(args):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return real(args)
    monkeypatch.setattr(C, "_arg_paths", flaky)
    _, read, _ = C._middle_facts(middle)
    assert read == ["first.py"]


# ── 4. native step: a context overflow goes up to the turn loop ─────────────

def test_a_context_overflow_is_raised_not_repaired_or_sent_as_text(monkeypatch):
    from aiforge_core.llm import client
    overflow = urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(
        b'{"error": "This model\'s maximum context length is 32768 tokens"}'))
    text_calls = []

    def raw(role, msgs, tools=None, tool_choice="auto"):
        raise overflow
    monkeypatch.setattr(client, "complete_raw", raw)
    monkeypatch.setattr(client, "complete", lambda *a, **k: text_calls.append(1) or "x")
    monkeypatch.setattr(_native, "_model_for", lambda role: "m-overflow")
    monkeypatch.setattr(_native, "_complete_repaired",
                        lambda *a, **k: pytest.fail("repair re-send"))
    fn = _native.make_native_complete_fn(session_id=None)
    with pytest.raises(urllib.error.HTTPError):
        fn("doer", [{"role": "system", "content": "s"}, {"role": "user", "content": "x"}])
    assert text_calls == []
    assert _native._NATIVE_CACHE.get("m-overflow") is not False
