"""run_script: several reads in one model call, read-only, off by default.

The payloads in the "refused" lists come from two reviews of the first
version, which escaped through allowed modules (``fnmatch.os``,
``re.enum.sys``), ``functools.update_wrapper`` with a class body, format
strings and ``t.sh`` shell lines. Each must stay refused.
"""
from __future__ import annotations

import collections
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from aiforge_core.runtime.chat_agent._tools import _script
from aiforge_core.runtime.chat_agent._tools._script import (
    _t_run_script,
    check_script,
    render_script_result,
)


@pytest.fixture(scope="session")
def sandbox_works(tmp_path_factory):
    """Whether this machine can run a script inside the OS sandbox (an old
    kernel, Landlock off, or a seccomp profile without landlock_* cannot)."""
    mp = pytest.MonkeyPatch()
    mp.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    mp.delenv("AIFORGE_CHAT_SCRIPT_SANDBOX", raising=False)
    try:
        res = _t_run_script({"code": "print(1)"}, str(tmp_path_factory.mktemp("probe")))
    finally:
        mp.undo()
    if os.environ.get("AIFORGE_TEST_REQUIRE_SCRIPT_SANDBOX") == "1":
        assert res.get("ok"), f"the script sandbox does not work here: {res}"
    return bool(res.get("ok"))


def _landlock_abi() -> int:
    import ctypes
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        return int(libc.syscall(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1)))
    except Exception:  # noqa: BLE001
        return -1


@pytest.fixture
def repo(tmp_path, monkeypatch, sandbox_works):
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    if sandbox_works:
        monkeypatch.delenv("AIFORGE_CHAT_SCRIPT_SANDBOX", raising=False)
    else:   # the tool's own behaviour is still tested; the OS test skips
        monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_SANDBOX", "off")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text(
        "def parse_x():\n    raise ValueError('x')\n\ndef helper():\n    return 1\n")
    (tmp_path / "src" / "b.py").write_text("from a import parse_x\nparse_x()\n")
    (tmp_path / "notes.txt").write_text("first line\nsecond line\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


# ── the language layer ─────────────────────────────────────────────────────

@pytest.mark.parametrize("code", [
    # imports of any kind (allowed modules led to os/sys)
    "import fnmatch\nfnmatch.os.mkdir('/tmp/x')",
    "import statistics",
    "import functools",
    "import subprocess as re",
    "from pathlib import Path as p",
    "from . import x",
    # class bodies (a __setattr__ read __globals__ through update_wrapper)
    "class W:\n    def setattr(self, k, v):\n        pass",
    "def __setattr__(self, k, v):\n    pass",
    "def _hidden():\n    pass",
    "f = lambda _x: _x",
    "print(_x=1)",
    # attribute and name tricks
    "().__class__",
    "x = (i for i in [])\nx.gi_frame",
    "'{0.__globals__}'.format(text)",
    "'{0}'.format_map({})",
    "'{0[k]}'.format({'k': 1})",
    "'{x.real}'.format(x=1)",
    "'{:{w.real}}'.format(1, w=2)",
    "f = '{}'.format\nfmt = 'x'\nfmt.format(1)",
    "f'{text.__globals__}'",
    "getattr(t, 'grep')",
    "type(1)",
    "eval('1')",
    "exec('1')",
    "__import__('os')",
    "def f():\n    global y",
    "async def f():\n    pass",
    # round 2: pattern matching read `_` attributes; except-as bound `_` names
    "match 5:\n    case int(__class__=c):\n        print(c)",
    "try:\n    pass\nexcept Exception as __builtins__:\n    pass",
])
def test_check_script_refuses_escapes(code):
    assert check_script(code)


@pytest.mark.parametrize("code", [
    "for _ in range(3):\n    pass",
    "a, _ = 'x:y'.split(':', 1)",
    "f = lambda _: 0",
    "try:\n    pass\nexcept Exception as _:\n    pass",
])
def test_the_bare_underscore_placeholder_is_allowed(code):
    assert check_script(code) is None


@pytest.mark.parametrize("code", [
    "import re, json, collections, itertools, math, os",
    "from collections import Counter, defaultdict",
    "import os.path",
    "import lib\nfrom lib import method",
    "with open('a.py') as f:\n    src = f.read()",
    "print('{}: {:>8} {name}'.format('a', 2, name='b'))",
    "import os\nprint(os.path.expanduser('~/x'))",
])
def test_plain_python_reading_is_allowed(code):
    assert check_script(code) is None


def test_check_script_accepts_a_plain_read_script():
    code = ("hits = text(t.grep('def ', 'src'))\n"
            "c = collections.Counter(l.split(':')[0] for l in hits.splitlines())\n"
            "rx = re.compile(r'def (\\w+)')\n"
            "def names(s):\n    return rx.findall(s)\n"
            "print(json.dumps(c.most_common(3)), math.sqrt(4), names(hits))\n"
            "print(list(itertools.islice(range(10), 3)))\n")
    assert check_script(code) is None


def test_empty_and_broken_scripts_are_explained():
    assert "empty" in check_script("  ")
    assert "syntax error" in check_script("def (")


# ── the operating-system layer ─────────────────────────────────────────────

@pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="no OS sandbox here")
def test_os_sandbox_stops_writes_exec_and_network(repo, monkeypatch, sandbox_works):
    """Loosen the language layer (test-only monkeypatch) and check the OS
    still refuses: a script that got past the first layer still cannot
    write, run a program or (Landlock ABI 4+, or macOS) open a TCP
    connection."""
    if not sandbox_works:
        pytest.skip("no OS sandbox on this machine")
    if sys.platform == "linux" and _landlock_abi() < 1:
        pytest.skip("Landlock unavailable: only AIFORGE_SANDBOX=1 lets scripts run here")
    import socket
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    monkeypatch.setattr(_script, "check_script", lambda code: None)
    monkeypatch.setattr(_script, "SAFE_BUILTINS",
                        _script.SAFE_BUILTINS + ("open", "__import__", "OSError"))
    code = (
        "def attempt(fn):\n"
        "    try:\n        fn()\n        return 'ALLOWED'\n"
        "    except Exception:\n        return 'refused'\n"
        "def write():\n    open('written.txt', 'w').write('x')\n"
        "def spawn():\n    __import__('subprocess').run(['true'])\n"
        "def connect():\n"
        f"    __import__('socket').create_connection(('127.0.0.1', {port}), timeout=2)\n"
        "print('write', attempt(write))\n"
        "print('spawn', attempt(spawn))\n"
        "print('connect', attempt(connect))\n"
        "def read():\n    open('/etc/hosts').read()\n"
        "def signal():\n    o = __import__('os')\n    o.kill(o.getppid(), 0)\n"
        "print('read', attempt(read))\n"
        "print('signal', attempt(signal))\n"
        "def udp():\n    __import__('socket').socket(2, 2)\n"
        "def unix():\n    __import__('socket').socket(1, 1)\n"
        "print('udp', attempt(udp))\n"
        "print('unix', attempt(unix))\n")
    try:
        res = _t_run_script({"code": code}, str(repo))
    finally:
        server.close()
    assert res["ok"], res
    assert "write refused" in res["output"], res["output"]
    assert "spawn refused" in res["output"], res["output"]
    if sys.platform == "darwin" or _landlock_abi() >= 4:
        assert "connect refused" in res["output"], res["output"]
    if sys.platform == "linux":      # seccomp and Landlock
        for what in ("udp", "unix", "read", "signal"):
            assert f"{what} refused" in res["output"], res["output"]
    assert not (repo / "written.txt").exists()


def test_macos_profile_quotes_paths(monkeypatch):
    monkeypatch.setattr(sys, "executable", '/opt/py"x/bin/python3')
    profile = _script._macos_profile()
    assert 'py\\"x' in profile and profile.startswith("(version 1)(deny default)")


def test_lazy_imports_still_work_inside_the_sandbox(repo):
    code = ("c = collections.Counter('abracadabra')\n"
            "print(c.most_common(2), 'é'.encode('latin-1'), 'x'.encode('ascii'))\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "('a', 5)" in res["output"]


def test_no_sandbox_means_no_script(repo, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("AIFORGE_SANDBOX", raising=False)
    monkeypatch.delenv("AIFORGE_CHAT_SCRIPT_SANDBOX", raising=False)
    res = _t_run_script({"code": "print(1)"}, str(repo))
    assert not res["ok"] and "needs an OS sandbox" in res["error"]
    monkeypatch.setenv("AIFORGE_SANDBOX", "1")
    assert _script._sandbox() == ([], "none", True)


# ── running a script ───────────────────────────────────────────────────────

def test_script_reads_through_the_tools_and_returns_only_its_output(repo):
    code = ("hits = text(t.grep('parse_x', 'src'))\n"
            "files = sorted({l.split(':')[0] for l in hits.splitlines() if ':' in l})\n"
            "print('files', len(files))\n"
            "print(text(t.read_lines('notes.txt', 1, 1)).strip())\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "files 2" in res["output"]
    assert "first line" in res["output"]
    assert "second line" not in res["output"]
    assert res["n_calls"] == res["n_reads"] == 2
    assert [c["tool"] for c in res["calls"]] == ["grep", "read_lines"]
    assert res["summary"].startswith("2 tool calls")


def test_positional_args_map_to_the_tool_params(repo):
    res = _t_run_script({"code": "print(text(t.read_lines('src/a.py', 1, 2)))"},
                        str(repo))
    assert res["ok"], res
    assert "def parse_x" in res["output"]
    assert res["calls"][0]["args"] == {"path": "src/a.py", "start": 1, "end": 2}


@pytest.mark.parametrize("name,args", [
    ("file_read", {"path": "/proc/self/environ"}),
    ("read_files", {"paths": "README.md,/proc/self/environ"}),
    ("read_files", {"paths": "x\n/proc/self/environ"}),
    ("read_files", {"paths": {"/proc/self/environ": 1}}),
    ("read_files", {"path": {"/proc/self/environ": 1}}),
    ("file_read", {"path": "~/.ssh/id_ed25519"}),
    ("read_files", {"paths": ["~/.aws/credentials"]}),
    ("grep", {"pattern": "KEY", "path": "~"}),
    ("find", {"name": "id_rsa"}),
    ("walk_tree", {"path": "~"}),
    ("file_read", {"path": object()}),
    ("file_read", {"path": "/home/someone/.ssh/id_rsa"}),
    ("file_read", {"path": "/root/.aws/credentials"}),
    ("file_read", {"path": "~/.config/gh/hosts.yml"}),
    ("file_read", {"path": "~/.claude/.credentials.json"}),
    ("file_read", {"path": ".env"}),
    ("read_files", {"paths": ["config/.env.production"]}),
    ("file_read", {"path": "certs/server.pem"}),
    ("grep", {"pattern": "x", "path": "deploy/.kube"}),
])
def test_private_paths_are_refused(repo, name, args):
    assert _script._path_refusal(name, args, str(repo))


def test_a_narrow_search_inside_a_folder_holding_private_ones_is_allowed(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(repo / "cfg"))   # private, inside
    assert _script._path_refusal("grep", {"pattern": "x", "path": "src"}, str(repo)) is None
    assert _script._path_refusal("grep", {"pattern": "x"}, str(repo))


def test_workspace_root_relative_paths_are_checked(repo, monkeypatch):
    monkeypatch.setattr(_script, "_bases", lambda cwd: [str(repo), "/"])
    assert _script._path_refusal("grep", {"pattern": "K", "path": "proc/self/environ"},
                                 str(repo))


@pytest.mark.parametrize("path", ["src/environment.py", "credentials.py",
                                  "docs/keys.md", "id_rsa_helper.py", "src/a.py"])
def test_names_close_to_secrets_are_allowed(repo, path):
    assert _script._path_refusal("file_read", {"path": path}, str(repo)) is None


def test_ordinary_paths_and_chat_workspaces_are_allowed(repo, monkeypatch, tmp_path_factory):
    cfg = tmp_path_factory.mktemp("cfg")
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(cfg))
    work = cfg / "chat-workspaces" / "session-1"
    work.mkdir(parents=True)
    assert _script._path_refusal("grep", {"pattern": "def", "path": "src"}, str(repo)) is None
    assert _script._path_refusal("read_files", {"paths": ["src/a.py", "src/b.py"]},
                                 str(repo)) is None
    assert _script._path_refusal("grep", {"pattern": "x"}, str(work)) is None
    assert _script._path_refusal("file_read", {"path": str(cfg / "aiforge.db")},
                                 str(work))


def test_lone_surrogates_in_output_are_replaced(repo):
    res = _t_run_script({"code": "print('a' + chr(0xD800) + 'b')"}, str(repo))
    assert res["ok"], res
    res["output"].encode("utf-8")              # would raise on a lone surrogate
    assert res["output"].startswith("a") and "b" in res["output"]


def test_result_limits_are_clamped(repo, monkeypatch):
    from aiforge_core.runtime.chat_agent._turn import _tool_dispatch
    seen = []
    real = _tool_dispatch._invoke_tool

    def spy(fn, name, args, cwd, task=None):
        seen.append(dict(args))
        return real(fn, name, args, cwd, task)
    monkeypatch.setattr(_tool_dispatch, "_invoke_tool", spy)
    res = _t_run_script({"code": "t.grep('def', 'src', limit=10**9)\n"
                                 "t.code_search('x', top_k='lots')\nprint('ok')"},
                        str(repo))
    assert res["ok"], res
    assert seen[0]["limit"] == _script._MAX_LIMIT
    assert "top_k" not in seen[1]


def test_private_paths_ignore_case_on_macos(repo, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert _script._path_refusal("file_read", {"path": "/DEV/fd/3"}, str(repo))


def test_scripts_read_like_normal_python(repo):
    code = ("import re, os\n"
            "from collections import Counter\n"
            "with open('src/a.py') as f:\n"
            "    src = f.read()\n"
            "print(re.findall(r'def (\\w+)', src))\n"
            "print(sorted(os.listdir('src')), os.path.exists('notes.txt'),\n"
            "      os.path.isdir('src'), os.path.exists('nope.txt'))\n"
            "print(Counter(open('notes.txt').read().split()).most_common(1))\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "['parse_x', 'helper']" in res["output"]
    assert "['a.py', 'b.py'] True True False" in res["output"]
    assert "('line', 2)" in res["output"]
    assert res["n_reads"] >= 5          # open() and os.* went through the tools


def test_os_walk_is_one_call_and_skips_build_folders(repo):
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "x.js").write_text("x")
    code = ("import os\n"
            "for root, dirs, files in os.walk('.'):\n"
            "    for f in files:\n"
            "        print(os.path.join(root, f))\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "src/a.py" in res["output"] and "notes.txt" in res["output"]
    assert "node_modules" not in res["output"] and ".git/" not in res["output"]
    assert res["n_calls"] == 1


def test_tool_results_read_as_attributes(repo):
    code = ("r = t.grep('parse_x', 'src')\n"
            "print(r.ok, len(r.matches), 'parse_x' in r.text)\n"
            "try:\n    r.nothing\nexcept AttributeError as e:\n    print('has:', e)\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "True 3 True" in res["output"] and "matches" in res["output"]


@pytest.mark.parametrize("code,err", [
    ("import os\nos.popen('ls').read()", "has no shell"),
    ("import os\nos.system('touch x.txt')", "has no shell"),
    ("import os\nos.remove('notes.txt')", "has no shell"),
    ("open('x.txt', 'w').write('y')", "cannot write"),
    ("open('/proc/self/environ').read()", "private"),
    ("import re\nre.enum", "AttributeError"),
    ("import json.tool as j\nj.sys", "ImportError"),
])
def test_writes_private_reads_and_module_internals_fail_at_run_time(repo, code, err):
    res = _t_run_script({"code": code}, str(repo))
    assert not res["ok"] and err in res["error"], res
    assert not (repo / "x.txt").exists()
    assert (repo / "notes.txt").exists()


def test_there_is_no_shell_and_no_write_tool(repo):
    for code in ("t.sh('rm -rf src')", "t.run_command('ls')", "t.file_write('x', 'y')"):
        res = _t_run_script({"code": code}, str(repo))
        assert not res["ok"] and "AttributeError" in res["error"], res
    assert (repo / "src" / "a.py").exists()


def test_private_paths_are_refused_and_the_script_can_go_on(repo):
    code = ("try:\n    t.file_read('/proc/self/environ')\n"
            "except Exception as e:\n    print('refused:', e)\n"
            "print('still here')\n")
    res = _t_run_script({"code": code}, str(repo))
    assert res["ok"], res
    assert "refused:" in res["output"] and "still here" in res["output"]
    assert res["n_calls"] == 1 and res["n_reads"] == 0
    assert "1 refused" in res["summary"]


def test_the_call_limit_stops_the_script_and_keeps_its_output(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_MAX_CALLS", "2")
    code = ("print('before')\n"
            "for i in range(100000):\n"
            "    try:\n        t.list_dir('.')\n"
            "    except Exception:\n        pass\n")
    res = _t_run_script({"code": code}, str(repo))
    assert not res["ok"] and "call limit" in res["error"]
    assert "before" in res["output"]
    assert res["n_calls"] == 2 and res["n_reads"] == 2


def test_calls_near_the_deadline_stop_the_script_and_keep_its_output(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_WALL_S", "4")
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_MAX_CALLS", "100000")
    code = "print('start')\nwhile True:\n    t.list_dir('.')\n"
    res = _t_run_script({"code": code}, str(repo))
    assert not res["ok"] and "time limit" in res["error"]
    assert "start" in res["output"]


def test_time_limit_stops_a_runaway_script(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_WALL_S", "1")
    res = _t_run_script({"code": "while True:\n    pass\n"}, str(repo))
    assert not res["ok"] and "time limit" in res["error"]


def test_script_error_names_the_line(repo):
    res = _t_run_script({"code": "x = 1\ny = {}['missing']\n"}, str(repo))
    assert not res["ok"]
    assert "KeyError" in res["error"] and "line 2" in res["error"]


def test_output_is_capped_in_the_child(repo, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_OUT_CHARS", "50")
    res = _t_run_script({"code": "for i in range(200):\n    print('x' * 100000)\n"},
                        str(repo))
    assert res["ok"], res
    assert "more chars cut" in res["output"]
    assert len(res["output"]) < 200


def test_child_gets_no_secrets_from_the_environment(monkeypatch):
    monkeypatch.setenv("AIFORGE_SECRET_TOKEN", "s3cr3t")
    env = _script._child_env()
    assert set(env) <= {"PATH", "LANG", "HOME", "SYSTEMROOT"}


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


# ── what the model and the loop see ────────────────────────────────────────

def test_the_model_reads_plain_output_then_a_call_summary():
    from aiforge_core.runtime.chat_agent._obs_text import render_observation
    res = {"ok": True, "output": "line\n" * 2000, "summary": "3 tool calls (3×grep)",
           "n_calls": 3, "n_reads": 3,
           "calls": [{"tool": "grep", "args": {"pattern": "p" * 5000}}] * 3}
    obs = render_observation("run_script", res, 20000)
    assert obs.startswith("line\n") and obs.endswith("[3 tool calls (3×grep)]")
    assert "pattern" not in obs
    assert render_script_result({"ok": False, "error": "boom"}, 100) == "error: boom"
    assert render_script_result({"ok": False, "error": "blocked", "next_step": "ask"},
                                100) == "ask\nerror: blocked"
    assert render_script_result({"output": "x" * 500}, 100).endswith("…[cut]")


def test_offered_natively_only_when_on(monkeypatch):
    from aiforge_core.runtime.chat_agent._tools._schemas import (
        NATIVE_TOOL_SCHEMAS,
        filter_native,
    )

    def names():
        return {s["function"]["name"]
                for s in filter_native(NATIVE_TOOL_SCHEMAS, mode="act", text="fix it")}
    monkeypatch.delenv("AIFORGE_CHAT_CODE_MODE", raising=False)
    assert "run_script" not in names()
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    assert "run_script" in names()


def test_registered_read_only_and_allowed_by_policy():
    from aiforge_core.runtime.chat_agent._registry import _READONLY_TOOLS, TOOLS
    from aiforge_core.runtime.chat_agent._turn._evidence import _kind
    from aiforge_core.runtime.tools import tool_policy
    assert "run_script" in TOOLS and "run_script" in _READONLY_TOOLS
    assert tool_policy.decide("run_script", {"code": "print(1)"})["policy"] \
        == tool_policy.ALLOW
    assert _kind("run_script", {"code": "x"}) == "read"


def test_probe_guard_counts_every_read_in_a_script():
    from aiforge_core.runtime.chat_agent._turn import _probe_guard as pg
    st = SimpleNamespace(edits_made=1, probe_edits_seen=1, read_streak=pg.READS_EVERY - 3,
                         script_reads=5, readonly_mode=False, plan_mode=False,
                         analyze_mode=False, native_on=False, cwd=None)
    note = pg.note(st, "run_script", {"code": "..."})
    assert st.read_streak == pg.READS_EVERY + 2
    assert " reads in a row" in note
    assert st.script_reads == 0


def test_new_script_output_counts_as_progress_once():
    from aiforge_core.runtime.chat_agent._turn._action import _record_read
    st = SimpleNamespace(read_sigs_ever=collections.OrderedDict(), reads_new=0,
                         read_sigs_seen=set())
    res = {"ok": True, "output": "def parse_x():\n    raise ValueError"}
    _record_read(st, "run_script", "sig-1", res, True, {"code": "x"})
    assert st.reads_new == 1 and "sig-1" in st.read_sigs_ever
    _record_read(st, "run_script", "sig-1", res, True, {"code": "x"})
    assert st.reads_new == 1
    assert not st.read_sigs_seen      # never skipped later as a duplicate read


# ── the nudge toward run_script ────────────────────────────────────────────

def _nudges(names, monkeypatch, mode="on"):
    from aiforge_core.runtime.chat_agent._turn import _script_nudge
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", mode)
    st = SimpleNamespace(native_on=True)
    return [bool(_script_nudge.note(st, n, {})) for n in names]


def test_nudge_after_five_single_reads_then_every_ten(monkeypatch):
    got = _nudges(["grep"] * 25, monkeypatch)
    assert [i + 1 for i, hit in enumerate(got) if hit] == [5, 15, 25]


def test_nudge_count_restarts_after_a_script_or_an_edit_not_bookkeeping(monkeypatch):
    got = _nudges(["grep", "grep", "plan_progress", "read_lines", "grep", "find",
                   "run_script", "grep", "grep", "grep", "grep", "file_patch",
                   "grep", "grep", "grep", "grep", "grep"],
                  monkeypatch)
    assert [i for i, hit in enumerate(got) if hit] == [5, 16]


def test_no_nudge_when_code_mode_is_off_or_the_nudge_is(monkeypatch):
    assert not any(_nudges(["grep"] * 6, monkeypatch, mode="off"))
    monkeypatch.setenv("AIFORGE_CHAT_SCRIPT_NUDGE", "0")
    assert not any(_nudges(["grep"] * 6, monkeypatch))
