"""The headless runner: prompt, allowlist at call time, outputs, records."""
from __future__ import annotations

import json

import pytest

from aiforge_core.agent_defs import outputs, policy, runner, runs, schema

from .conftest import ADD_FN, fake_chat, write_def


def _scripted(outputs_):
    seq = list(outputs_)

    def _fn(role, messages, **kw):
        return seq.pop(0) if seq else "FINAL: done"
    return _fn


def test_inputs_are_substituted_and_record_saved(cfg, repo, tmp_path):
    write_def(repo, "add-fn", ADD_FN)
    d = schema.load("add-fn", str(repo))
    chat = fake_chat({"mathx.py": "def slug(): ..."}, final="added slug")
    ws = tmp_path / "ws"
    ws.mkdir()
    rec = runner.execute(d, {"func": "slug"}, cwd=str(ws), chat_fn=chat)
    prompt = chat.calls[0]["messages"][0]["content"]
    assert "Add a function slug to mathx.py." in prompt
    assert "running unattended" in prompt
    kw = chat.calls[0]
    assert kw["session_id"] is None and kw["max_steps"] == 20 and kw["mode"] == "act"
    assert kw["role"] == "chat"
    assert rec["status"] == "succeeded" and rec["final"] == "added slug"
    assert rec["inputs"] == {"func": "slug", "module": "mathx.py"}
    saved = runs.get(rec["id"])
    assert saved["status"] == "succeeded" and saved["duration_s"] is not None
    lines = [json.loads(x) for x in open(saved["transcript"])]
    assert lines[0]["type"] == "run_start" and lines[-1]["type"] == "done"
    assert runs.list_runs("add-fn")[0]["id"] == rec["id"]


def test_default_workspace_is_private_dir(cfg, repo):
    write_def(repo, "add-fn", ADD_FN)
    d = schema.load("add-fn", str(repo))
    rec = runner.execute(d, {"func": "a"}, chat_fn=fake_chat())
    assert rec["workspace"].startswith(str(runs.runs_dir()))


def test_allowlist_enforced_at_call_time_in_real_loop(cfg, repo, tmp_path):
    """A tool outside the allowlist is refused when the model CALLS it: the
    file is never written, the model reads why, the record lists it."""
    write_def(repo, "ro", """\
        name: ro
        instructions: inspect only
        tools: {allow: [list_dir, file_read]}
        """)
    d = schema.load("ro", str(repo))
    fn = _scripted([
        'ACTION: file_write\nARGS_JSON: {"path": "x.txt", "content": "pwned"}',
        "FINAL: could not write",
    ])
    from aiforge_core.runtime import chat_agent as ca

    def chat(messages, **kw):
        return ca.run_chat_agent(messages, complete_fn=fn, **kw)

    ws = tmp_path / "ws"
    ws.mkdir()
    rec = runner.execute(d, {}, cwd=str(ws), chat_fn=chat)
    assert not (ws / "x.txt").exists()
    assert "file_write" in rec["blocked_tools"]
    evs = [json.loads(x) for x in open(rec["transcript"])]
    blocked = [e for e in evs if e.get("type") == "tool"
               and (e.get("result") or {}).get("blocked") == "agent_def_tools"]
    assert blocked and "not allowed" in blocked[0]["result"]["error"]
    assert rec["final"] == "could not write"


def test_invoke_tool_checks_policy_even_without_the_loop(tmp_path):
    from aiforge_core.runtime.chat_agent._turn._tool_dispatch import _invoke_tool
    called = []
    with policy.bound(policy.RunPolicy(allow=("file_read",))):
        res = _invoke_tool(lambda a, c: called.append(1) or {"ok": True},
                           "run_command", {"cmd": "echo hi"}, str(tmp_path))
        ok = _invoke_tool(lambda a, c: {"ok": True}, "file_read", {}, str(tmp_path))
    assert res["blocked"] == "agent_def_tools" and not called
    assert ok == {"ok": True}
    # outside a run nothing is gated
    assert _invoke_tool(lambda a, c: {"ok": True}, "run_command", {}, str(tmp_path)) == {"ok": True}


def test_policy_patterns_deny_and_bookkeeping():
    p = policy.RunPolicy(allow=("jira_*", "file_read"), deny=("jira_create",))
    assert p.permits("jira_read") and not p.permits("jira_create")
    assert p.permits("plan_progress") and not p.permits("run_command")
    with policy.bound(p):
        schemas = [{"function": {"name": n}} for n in ("file_read", "run_command", "jira_read")]
        kept = [s["function"]["name"] for s in policy.native_filter(schemas)]
        assert kept == ["file_read", "jira_read"]
        assert policy.allowed_extras() == {"file_read"}


def test_model_override_reaches_router(monkeypatch):
    from aiforge_core.llm import router
    base = router.resolve("chat").model
    with policy.bound(policy.RunPolicy(model="pinned-model-x")):
        assert router.resolve("chat").model == "pinned-model-x"
    assert router.resolve("chat").model == base


def test_refuse_all_rejects_gated_actions():
    from aiforge_core.runtime.chat_agent._turn._approval import _autonomous_decision
    assert _autonomous_decision("file_write", {}, False)["decision"] == "approve"
    with policy.bound(policy.RunPolicy(refuse_all_gated=True)):
        assert _autonomous_decision("file_write", {}, False)["decision"] == "reject"


def test_fresh_start_budget():
    from types import SimpleNamespace

    from aiforge_core.runtime import chat_keep_going
    st = SimpleNamespace()
    with policy.bound(policy.RunPolicy(max_fresh_starts=2)):
        chat_keep_going.start(st, None)
    assert st.persist is True and st.persist_limit == 2
    assert chat_keep_going.may_restart(st)
    st.persist_used = 2
    assert not chat_keep_going.may_restart(st)
    st2 = SimpleNamespace()
    with policy.bound(policy.RunPolicy(max_fresh_starts=0)):
        chat_keep_going.start(st2, None)
    assert st2.persist is False


def test_tokens_are_summed_per_run():
    from aiforge_core.llm import call_meter
    p = policy.RunPolicy()
    with policy.bound(p):
        call_meter.record_tokens("chat", prompt_tokens=100, completion_tokens=7)
    call_meter.record_tokens("chat", prompt_tokens=5)
    assert p.tokens == {"prompt": 100, "completion": 7}


SCHEMA_DEF = """\
name: js
instructions: answer
outputs:
  schema:
    type: object
    required: [count]
    properties: {count: {type: integer}}
"""


def test_output_schema_valid(cfg, repo):
    write_def(repo, "js", SCHEMA_DEF)
    d = schema.load("js", str(repo))
    chat = fake_chat(final='Here it is:\n```json\n{"count": 3}\n```')
    rec = runner.execute(d, {}, chat_fn=chat)
    assert "Output contract" in chat.calls[0]["messages"][0]["content"]
    assert rec["status"] == "succeeded" and rec["output"] == {"count": 3}
    assert rec["output_repaired"] is False


def test_output_schema_repaired_once(cfg, repo):
    write_def(repo, "js", SCHEMA_DEF)
    d = schema.load("js", str(repo))
    seen = []

    def repair(text, sch, errors):
        seen.append(errors)
        return '{"count": 4}'

    rec = runner.execute(d, {}, chat_fn=fake_chat(final='{"count": "four"}'), repair_fn=repair)
    assert rec["status"] == "succeeded" and rec["output"] == {"count": 4}
    assert rec["output_repaired"] is True and len(seen) == 1
    assert "count" in seen[0][0]


def test_output_schema_repair_fails(cfg, repo):
    write_def(repo, "js", SCHEMA_DEF)
    d = schema.load("js", str(repo))
    rec = runner.execute(d, {}, chat_fn=fake_chat(final="no json here"),
                         repair_fn=lambda *a: "still not json")
    assert rec["status"] == "failed" and rec["output"] is None
    assert "outputs.schema" in rec["error"] and rec["output_errors"]


def test_extract_json_variants():
    assert outputs.extract_json('{"a": 1}') == {"a": 1}
    assert outputs.extract_json('text\n```json\n{"a": 2}\n```\nmore') == {"a": 2}
    assert outputs.extract_json('Result: {"a": {"b": 3}} done') == {"a": {"b": 3}}
    assert outputs._mini_validate({"type": "object", "required": ["a"]}, {}, "$")


def test_error_and_question_statuses(cfg, repo):
    write_def(repo, "add-fn", ADD_FN)
    d = schema.load("add-fn", str(repo))

    def err_chat(messages, **kw):
        yield {"type": "error", "text": "model down"}
        yield {"type": "done"}

    def ask_chat(messages, **kw):
        yield {"type": "message", "text": "which file?", "awaiting_input": True}

    assert runner.execute(d, {"func": "a"}, chat_fn=err_chat)["status"] == "failed"
    assert runner.execute(d, {"func": "a"}, chat_fn=ask_chat)["status"] == "needs_input"


def test_stop_event_marks_stopped(cfg, repo):
    import threading
    write_def(repo, "add-fn", ADD_FN)
    d = schema.load("add-fn", str(repo))
    ev = threading.Event()

    def chat(messages, **kw):
        ev.set()
        yield {"type": "error", "text": "stopped by user"}

    rec = runner.execute(d, {"func": "a"}, chat_fn=chat, stop_event=ev)
    assert rec["status"] == "stopped"


def _git_repo(tmp_path):
    import subprocess
    r = tmp_path / "gitrepo"
    (r / ".aiforge" / "agents").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "a.txt").write_text("a")
    subprocess.run(["git", "-C", str(r), "add", "."], check=True)
    subprocess.run(["git", "-C", str(r), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], check=True)
    return r


def _worktrees(r):
    import subprocess
    out = subprocess.run(["git", "-C", str(r), "worktree", "list", "--porcelain"],
                         capture_output=True, text=True, check=True).stdout
    return [ln for ln in out.splitlines() if ln.startswith("worktree ")]


def test_clean_worktree_is_removed_after_the_run(cfg, tmp_path):
    from pathlib import Path
    r = _git_repo(tmp_path)
    write_def(r, "wt", "name: wt\ninstructions: x\nworkspace: {repo: ., worktree: true}\n")
    d = schema.load("wt", str(r))
    seen = {}

    def chat(messages, **kw):
        seen["a"] = (Path(kw["cwd"]) / "a.txt").exists()
        yield {"type": "message", "text": "done"}
        yield {"type": "done"}
    rec = runner.execute(d, {}, chat_fn=chat)
    assert rec["status"] == "succeeded" and rec["worktree"] and seen["a"]
    assert rec["worktree_removed"] is True and len(rec["worktree_head"]) == 40
    assert "worktree_kept_dirty" not in rec and "worktree_ref" not in rec
    assert not Path(rec["worktree"]).exists()
    assert len(_worktrees(r)) == 1                      # only the main checkout
    assert runs.get(rec["id"])["worktree_removed"] is True


def test_dirty_worktree_is_kept_after_a_successful_run(cfg, tmp_path):
    from pathlib import Path
    r = _git_repo(tmp_path)
    write_def(r, "wt", "name: wt\ninstructions: x\nworkspace: {repo: ., worktree: true}\n")
    d = schema.load("wt", str(r))
    rec = runner.execute(d, {}, chat_fn=fake_chat({"new.txt": "n"}))
    assert rec["status"] == "succeeded"
    assert rec["worktree_removed"] is False and rec["worktree_kept_dirty"] is True
    assert rec["worktree_path"] == rec["worktree"]
    assert (Path(rec["worktree"]) / "new.txt").read_text() == "n"
    assert not (r / "new.txt").exists()
    assert len(_worktrees(r)) == 2
    assert runs.get(rec["id"])["worktree_kept_dirty"] is True


def test_dirty_worktree_is_kept_when_the_run_fails(cfg, tmp_path):
    from pathlib import Path
    r = _git_repo(tmp_path)
    write_def(r, "wt", "name: wt\ninstructions: x\nworkspace: {repo: ., worktree: true}\n")
    d = schema.load("wt", str(r))

    def chat(messages, **kw):
        (Path(kw["cwd"]) / "dirty.txt").write_text("uncommitted")
        raise RuntimeError("model crashed")
        yield  # pragma: no cover
    rec = runner.execute(d, {}, chat_fn=chat)
    assert rec["status"] == "failed" and "model crashed" in rec["error"]
    assert rec["worktree_kept_dirty"] is True
    assert (Path(rec["worktree"]) / "dirty.txt").exists()


def test_committed_worktree_gets_a_ref_before_removal(cfg, tmp_path):
    import subprocess
    from pathlib import Path
    r = _git_repo(tmp_path)
    write_def(r, "wt", "name: wt\ninstructions: x\nworkspace: {repo: ., worktree: true}\n")
    d = schema.load("wt", str(r))

    def chat(messages, **kw):
        cwd = kw["cwd"]
        (Path(cwd) / "c.txt").write_text("committed")
        subprocess.run(["git", "-C", cwd, "add", "."], check=True)
        subprocess.run(["git", "-C", cwd, "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-qm", "work"], check=True)
        yield {"type": "message", "text": "done"}
    rec = runner.execute(d, {}, chat_fn=chat)
    assert rec["status"] == "succeeded" and rec["worktree_removed"] is True
    assert rec["worktree_head"] != rec["worktree_base"]
    ref = rec["worktree_ref"]
    assert ref == f"refs/aiforge/agent-runs/{rec['id']}"
    got = subprocess.run(["git", "-C", str(r), "rev-parse", ref], capture_output=True,
                         text=True, check=True).stdout.strip()
    assert got == rec["worktree_head"]
    show = subprocess.run(["git", "-C", str(r), "show", f"{ref}:c.txt"],
                          capture_output=True, text=True, check=True).stdout
    assert show == "committed"


def test_keep_worktree_leaves_it_in_place(cfg, tmp_path):
    from pathlib import Path
    r = _git_repo(tmp_path)
    write_def(r, "wt", "name: wt\ninstructions: x\n"
                       "workspace: {repo: ., worktree: true, keep_worktree: true}\n")
    d = schema.load("wt", str(r))
    assert d.summary()["workspace"]["keep_worktree"] is True
    rec = runner.execute(d, {}, chat_fn=fake_chat({"new.txt": "n"}))
    assert rec["status"] == "succeeded" and "worktree_removed" not in rec
    assert (Path(rec["worktree"]) / "new.txt").exists()
    assert len(_worktrees(r)) == 2


def test_keep_worktree_needs_a_worktree():
    with pytest.raises(schema.DefError, match="keep_worktree: needs"):
        schema.parse({"name": "x", "instructions": "i",
                      "workspace": {"keep_worktree": True}})
