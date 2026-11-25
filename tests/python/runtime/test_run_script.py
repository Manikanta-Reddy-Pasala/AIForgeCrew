"""run_script: several reads in one model call, read-only, off by default."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from aiforge_core.runtime.chat_agent._readonly_shell import readonly_pipeline
from aiforge_core.runtime.chat_agent._tools import _script
from aiforge_core.runtime.chat_agent._tools._script import _t_run_script, check_script


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "def parse_x():\n    raise ValueError('x')\n\ndef helper():\n    return 1\n")
    (tmp_path / "src" / "b.py").write_text("from a import parse_x\nparse_x()\n")
    (tmp_path / "notes.txt").write_text("first line\nsecond line\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


# ── the syntax check ───────────────────────────────────────────────────────

@pytest.mark.parametrize("code", [
    "open('x', 'w').write('y')",
    "import os",
    "import subprocess",
    "from pathlib import Path",
    "import operator",
    "import string",
    "().__class__",
    "x = (i for i in []); x.gi_frame",
    "eval('1')",
    "exec('1')",
    "getattr(t, 'grep')",
    "__import__('os')",
    "def f():\n    global y\n",
    "from . import x",
])
def test_check_script_refuses_what_could_write_or_escape(code):
    assert check_script(code)


def test_check_script_accepts_a_plain_read_script():
    code = ("import re, collections\n"
            "hits = text(t.grep('def ', 'src'))\n"
            "c = collections.Counter(l.split(':')[0] for l in hits.splitlines())\n"
            "class E(Exception):\n    pass\n"
            "print(c.most_common(3))\n")
    assert check_script(code) is None


def test_empty_and_broken_scripts_are_explained():
    assert "empty" in check_script("  ")
    assert "syntax error" in check_script("def (")


# ── the read-only shell check ──────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "cd /r && grep -n foo src/a.rs | head -20",
    "grep -in foo a.txt",
    "grep -o 'x[0-9]' a.txt",
    "cd /r && git diff --stat 2>&1",
    "jar tf lib.jar | grep Model",
    "cd /r && sed -n '10,40p' a.java",
    "find . -name '*.kt' 2>/dev/null | xargs grep -l Foo",
    "cd /r && timeout 30 cat a.txt",
    "tail -n 50 build.log",
])
def test_readonly_pipeline_accepts_reads(cmd):
    assert readonly_pipeline(cmd)


@pytest.mark.parametrize("cmd", [
    "cd /r && mvn -q test",
    "sed -i 's/a/b/' f",
    "sed -ni 'p' f",
    "sed -n 'w out.txt' f",
    "cat a > b",
    "cd /r && rm -rf target",
    "find . -name x -delete",
    "find . -exec rm {} ;",
    "git checkout -- f",
    "echo $(whoami)",
    "sort -o out.txt in.txt",
    "jar xf lib.jar",
    "tail -f app.log",
    "ls | xargs rm",
    "python3 -c 'print(1)'",
    "",
])
def test_readonly_pipeline_refuses_writes_and_unknown_programs(cmd):
    assert not readonly_pipeline(cmd)


# ── running a script ───────────────────────────────────────────────────────

def test_script_reads_through_the_tools_and_returns_only_its_output(repo):
    code = ("hits = text(t.grep('parse_x', 'src'))\n"
            "files = sorted({l.split(':')[0] for l in hits.splitlines() if ':' in l})\n"
            "print('files', len(files))\n"
            "print(text(t.sh('cat notes.txt | head -1')).strip())\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "files 2" in res["output"]
    assert "first line" in res["output"]
    assert "second line" not in res["output"]
    assert res["n_calls"] == 2
    assert [c["tool"] for c in res["calls"]] == ["grep", "run_command"]
    assert all(c["ok"] for c in res["calls"])


def test_positional_args_map_to_the_tool_params(repo):
    res = _t_run_script({"code": "print(text(t.read_lines('src/a.py', 1, 2)))"},
                        str(repo))
    assert res["ok"], res
    assert "def parse_x" in res["output"]
    assert res["calls"][0]["args"] == {"path": "src/a.py", "start": 1, "end": 2}


def test_a_writing_shell_line_is_refused_and_the_script_can_go_on(repo):
    code = ("try:\n    t.sh('rm -rf src')\n"
            "except Exception as e:\n    print('refused:', e)\n"
            "print('still here')\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "refused:" in res["output"] and "still here" in res["output"]
    assert res["calls"][0]["ok"] is False and res["calls"][0]["refused"]
    assert (repo / "src" / "a.py").exists()


def test_a_tool_outside_the_script_list_is_refused(repo):
    res = _t_run_script({"code": "t.file_write('x.txt', 'y')"}, str(repo))
    assert not res["ok"]
    assert "no tool t.file_write" in res["error"]
    assert not (repo / "x.txt").exists()


def test_call_limit(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_MAX_CALLS", "2")
    code = "for i in range(3):\n    t.list_dir('.')\n"
    res = _t_run_script({"code": code}, str(repo))
    assert not res["ok"]
    assert "call limit" in res["error"]
    assert res["n_calls"] == 3 and res["calls"][-1]["ok"] is False


def test_time_limit_stops_a_runaway_script(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_WALL_S", "1")
    res = _t_run_script({"code": "while True:\n    pass\n"}, str(repo))
    assert not res["ok"] and "time limit" in res["error"]


def test_script_error_names_the_line(repo):
    res = _t_run_script({"code": "x = 1\ny = {}['missing']\n"}, str(repo))
    assert not res["ok"]
    assert "KeyError" in res["error"] and "line 2" in res["error"]


def test_output_is_capped(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_OUT_CHARS", "50")
    res = _t_run_script({"code": "print('x' * 500)"}, str(repo))
    assert res["ok"] and "more chars cut" in res["output"]
    assert len(res["output"]) < 200


def test_child_gets_no_secrets_from_the_environment(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_SECRET_TOKEN", "s3cr3t")
    env = _script._child_env()
    assert "AIFORGE_SECRET_TOKEN" not in env and set(env) <= {
        "PATH", "PYTHONIOENCODING", "LANG", "SYSTEMROOT"}


def test_off_by_default(repo, monkeypatch):
    monkeypatch.delenv("AIFORGE_CHAT_CODE_MODE", raising=False)
    res = _t_run_script({"code": "print(1)"}, str(repo))
    assert not res["ok"] and "turned off" in res["error"]


def test_code_mode_setting(monkeypatch):
    monkeypatch.delenv("AIFORGE_CHAT_CODE_MODE", raising=False)
    assert not _script.code_mode_on(native=True)
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "auto")
    assert _script.code_mode_on(native=True) and not _script.code_mode_on(native=False)
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    assert _script.code_mode_on(native=False)


# ── wiring ─────────────────────────────────────────────────────────────────

def test_offered_natively_only_when_on(monkeypatch):
    from aiforge_core.runtime.chat_agent._tools._schemas import (
        NATIVE_TOOL_SCHEMAS, filter_native)

    def names():
        return {s["function"]["name"]
                for s in filter_native(NATIVE_TOOL_SCHEMAS, mode="act", text="fix it")}
    monkeypatch.delenv("AIFORGE_CHAT_CODE_MODE", raising=False)
    assert "run_script" not in names()
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    assert "run_script" in names()


def test_registered_read_only_and_allowed_by_policy():
    from aiforge_core.runtime.chat_agent._registry import _READONLY_TOOLS, TOOLS
    from aiforge_core.runtime.tools import tool_policy
    assert "run_script" in TOOLS and "run_script" in _READONLY_TOOLS
    assert tool_policy.decide("run_script", {"code": "print(1)"})["policy"] \
        == tool_policy.ALLOW


def test_probe_guard_counts_every_read_in_a_script():
    from aiforge_core.runtime.chat_agent._turn import _probe_guard as pg
    st = SimpleNamespace(edits_made=1, probe_edits_seen=1, read_streak=pg.READS_EVERY - 3,
                         script_reads=5, readonly_mode=False, plan_mode=False,
                         analyze_mode=False, native_on=False, cwd=None)
    note = pg.note(st, "run_script", {"code": "..."})
    assert st.read_streak == pg.READS_EVERY + 2
    assert " reads in a row" in note
    assert st.script_reads == 0
