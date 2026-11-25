"""run_script: several reads in one model call.

The local model asks for one tool call per reply, so a turn that reads ten
things costs ten model calls, each re-reading the whole prompt. With
``run_script`` the model writes a short Python script that calls the read
tools as functions (``t.grep(...)``, ``t.read_lines(...)``, ``t.sh(...)``),
loops and filters in code, and prints only what it needs. One model call;
the tool results stay in the script, and only the printed text comes back.

How it stays read-only:

* The script runs in a child ``python -I`` with no ``open``, ``exec``,
  ``eval``, no dunder or frame attributes and imports from a short list of
  pure modules only (checked on the syntax tree, and again by the child's
  builtins). This guards against a model's mistakes and a careless script,
  not against hostile code: under ``AIFORGE_SANDBOX`` the whole box is the
  boundary.
  On Linux and macOS the child may not write a file (``RLIMIT_FSIZE`` 0).
* Every ``t.<tool>`` call goes back to this process over the child's
  stdin/stdout and runs through ``_invoke_tool``, the same path as a direct
  call. Only the read tools in :data:`SCRIPT_TOOLS` are offered, and only
  when the tool policy allows them outright and no PreToolUse hook watches
  them; anything else is refused with "call it directly". ``t.sh`` runs a
  shell line only when :func:`readonly_pipeline` accepts it.
* Limits: :func:`max_calls` tool calls, :func:`wall_s` seconds in all,
  :func:`out_chars` characters of printed output.

Off unless ``AIFORGE_CHAT_CODE_MODE`` is ``on`` or ``auto`` (``auto``: only
when the model is driven through native tool calling).
"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time

#: Read tools a script may call, with their positional argument names.
SCRIPT_TOOLS: dict[str, tuple[str, ...]] = {
    "file_read": ("path", "symbol", "full"),
    "read_files": ("paths",),
    "read_lines": ("path", "start", "end"),
    "list_dir": ("path",),
    "find": ("name", "kind"),
    "grep": ("pattern", "path"),
    "git_status": ("path",),
    "git_diff": ("path",),
    "git_log": ("path", "limit"),
    "git_blame": ("path",),
    "code_search": ("query", "top_k", "path"),
    "codegraph_query": ("query", "symbol"),
    "codegraph_explore": ("query", "symbol"),
    "codegraph_callers": ("symbol", "path"),
    "codegraph_callees": ("symbol", "path"),
    "codegraph_impact": ("symbol", "path"),
    "memory_lookup": ("query",),
    "skill_search": ("query",),
    "sh": ("cmd",),
}

#: Modules a script may import: pure computation, no I/O.
ALLOWED_IMPORTS = frozenset({
    "re", "json", "collections", "itertools", "functools", "math", "textwrap",
    "difflib", "fnmatch", "statistics", "bisect", "heapq",
})
# Not ``operator`` (attrgetter) or ``string`` (Formatter.get_field): both
# reach any attribute by name, past the check below.

#: Names a script may not use at all.
BANNED_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__", "globals", "locals",
    "vars", "getattr", "setattr", "delattr", "input", "breakpoint", "help",
    "memoryview", "exit", "quit", "dir",
})

#: Attributes that lead from a value to a frame, code or globals (and from
#: there to the real builtins); none starts with "_", so they are named here.
BANNED_ATTRS = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await",
    "ag_frame", "ag_code", "ag_await", "f_back", "f_globals", "f_locals",
    "f_builtins", "f_code", "tb_frame", "tb_next", "func_globals", "func_code",
    "mro", "format_map",
})

#: Builtins the child hands the script.
SAFE_BUILTINS = (
    "abs", "all", "any", "ascii", "bin", "bool", "bytes", "callable", "chr",
    "dict", "divmod", "enumerate", "filter", "float", "format", "frozenset",
    "hash", "hex", "int", "isinstance", "issubclass", "iter", "len", "list",
    "map", "max", "min", "next", "oct", "ord", "pow", "print", "range", "repr",
    "reversed", "round", "set", "slice", "sorted", "str", "sum", "tuple", "zip",
    "Exception", "ValueError", "KeyError", "IndexError", "TypeError",
    "StopIteration", "RuntimeError", "AttributeError", "ImportError",
    "ZeroDivisionError", "LookupError", "NotImplementedError", "__build_class__",
)


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def max_calls() -> int:
    return _env_int("AIFORGE_CHAT_SCRIPT_MAX_CALLS", 30)


def wall_s() -> int:
    return _env_int("AIFORGE_CHAT_SCRIPT_WALL_S", 60)


def out_chars() -> int:
    return _env_int("AIFORGE_CHAT_SCRIPT_OUT_CHARS", 8000)


def code_mode_on(native: bool = True) -> bool:
    """``AIFORGE_CHAT_CODE_MODE``: ``off`` (default), ``on``, or ``auto``
    (only when the model is driven through native tool calling)."""
    mode = os.environ.get("AIFORGE_CHAT_CODE_MODE", "off").strip().lower()
    if mode in ("1", "true", "yes", "on"):
        return True
    return mode == "auto" and bool(native)


def check_script(code: str) -> str | None:
    """Why the script may not run, or None. Checked before any process starts."""
    if not code.strip():
        return "empty script: pass Python source in `code`"
    try:
        tree = ast.parse(code, "<script>", "exec")
    except SyntaxError as exc:
        return f"syntax error line {exc.lineno}: {exc.msg}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_IMPORTS:
                    return (f"line {node.lineno}: import {alias.name} is not allowed "
                            f"(allowed: {', '.join(sorted(ALLOWED_IMPORTS))})")
        elif isinstance(node, ast.ImportFrom):
            if node.level or (node.module or "").split(".")[0] not in ALLOWED_IMPORTS:
                return (f"line {node.lineno}: import from {node.module} is not allowed "
                        f"(allowed: {', '.join(sorted(ALLOWED_IMPORTS))})")
        elif isinstance(node, ast.Name):
            if node.id in BANNED_NAMES or node.id.startswith("__"):
                return (f"line {node.lineno}: `{node.id}` is not available in a "
                        "script; read files with t.read_lines / t.file_read")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in BANNED_ATTRS:
                return f"line {node.lineno}: `.{node.attr}` is not available in a script"
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            return f"line {node.lineno}: global/nonlocal are not available in a script"
    return None


#: The child: runs the script with ``t`` and ``text`` and nothing else; tool
#: calls go to the parent as JSON lines; print() is captured. The last line
#: it writes is ``{"done": ...}``.
_RUNNER = r'''
import builtins, io, json, sys, traceback
_out, _in = sys.stdout, sys.stdin
_req = json.loads(_in.readline())
_TOOLS = _req["tools"]
_ALLOWED = set(_req["imports"])
_real_import = builtins.__import__

def _imp(name, globals=None, locals=None, fromlist=(), level=0):
    if level or name.split(".")[0] not in _ALLOWED:
        raise ImportError("import %s is not allowed in a script" % name)
    return _real_import(name, globals, locals, fromlist, level)

class ToolRefused(Exception):
    pass

def _call(tool, args):
    _out.write(json.dumps({"call": tool, "args": args}, default=str) + "\n")
    _out.flush()
    line = _in.readline()
    if not line:
        raise SystemExit(3)
    rep = json.loads(line)
    if "refused" in rep:
        raise ToolRefused(rep["refused"])
    return rep["result"]

class _T:
    def __getattr__(self, name):
        if name not in _TOOLS:
            raise AttributeError("no tool t.%s; tools: %s" % (name, ", ".join(sorted(_TOOLS))))
        params = _TOOLS[name]
        def call(*a, **kw):
            if len(a) > len(params):
                raise TypeError("t.%s takes at most %d positional args (%s)"
                                % (name, len(params), ", ".join(params)))
            for p, v in zip(params, a):
                kw.setdefault(p, v)
            return _call(name, kw)
        return call

def text(result):
    """The text of a tool result (content, output, matches, ...)."""
    if isinstance(result, dict):
        for key in ("content", "output", "stdout", "matches", "text", "results", "error"):
            val = result.get(key)
            if val:
                if isinstance(val, str):
                    return val
                if isinstance(val, list):
                    return "\n".join(v if isinstance(v, str) else json.dumps(v, default=str)
                                     for v in val)
                return json.dumps(val, default=str)
        return json.dumps(result, default=str)
    return "" if result is None else str(result)

_buf = io.StringIO()
_safe = {k: getattr(builtins, k) for k in _req["builtins"] if hasattr(builtins, k)}
_safe["__import__"] = _imp
_g = {"__builtins__": _safe, "__name__": "__script__", "t": _T(), "text": text}
sys.stdout = sys.stderr = _buf
_status = {"ok": True}
try:
    exec(compile(_req["code"], "<script>", "exec"), _g)
except SystemExit:
    raise
except BaseException as exc:
    tb = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "<script>"]
    where = (" (line %d)" % tb[-1].lineno) if tb else ""
    _status = {"ok": False, "error": "%s: %s%s" % (type(exc).__name__, exc, where)}
_status["output"] = _buf.getvalue()
_out.write(json.dumps({"done": _status}, default=str) + "\n")
_out.flush()
'''


def _limits() -> None:  # runs in the child before exec
    try:
        import resource
        import signal
        # A write then fails with EFBIG instead of the signal killing the child.
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        cpu = wall_s() + 5
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        if sys.platform.startswith("linux"):
            mem = 1 << 30
            resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    except Exception:  # noqa: BLE001 — limits are a second layer
        pass


def _child_env() -> dict:
    """No secrets in the child: only what Python needs to start."""
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8",
           "LANG": os.environ.get("LANG", "C.UTF-8")}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
    return env


def _readonly_shell(cmd) -> bool:
    from .._native import _readonly_command
    from .._readonly_shell import readonly_pipeline
    return _readonly_command(cmd) or readonly_pipeline(cmd)


def _refusal(name: str, args: dict, cwd: str) -> tuple[str, dict, str | None]:
    """``(tool, args, why_not)`` for one call from a script."""
    from aiforge_core.runtime import hooks
    from aiforge_core.runtime.tools import tool_policy

    from .._registry import TOOLS
    if name == "sh":
        cmd = args.get("cmd")
        if not _readonly_shell(cmd):
            return name, args, ("t.sh runs read-only lines only (grep, cat, sed -n, "
                                "git log/diff/show, ls, find, ...); call run_command "
                                "directly for anything else")
        name, args = "run_command", {"cmd": cmd}
    elif name not in SCRIPT_TOOLS or name not in TOOLS:
        return name, args, f"t.{name} is not a script tool"
    try:
        if tool_policy.decide(name, args)["policy"] != tool_policy.ALLOW:
            return name, args, (f"{name} with these arguments needs approval: "
                                "call it directly, not from a script")
    except Exception:  # noqa: BLE001 — unsure: do not run it here
        return name, args, f"{name} could not be checked: call it directly"
    if hooks.has_matching("PreToolUse", name, cwd):
        return name, args, f"a hook watches {name}: call it directly"
    return name, args, None


def _run_inner(name: str, args, cwd: str) -> tuple[dict, dict]:
    """``(reply_to_child, record)`` for one tool call from the script."""
    from .._registry import TOOLS
    from .._turn._tool_dispatch import _invoke_tool
    if not isinstance(args, dict):
        args = {}
    tool, real_args, why = _refusal(name, args, cwd)
    record = {"tool": tool, "args": real_args}
    if why:
        record["ok"] = False
        record["refused"] = why
        return {"refused": why}, record
    result = _invoke_tool(TOOLS[tool], tool, json.loads(json.dumps(real_args, default=str)), cwd)
    record["ok"] = bool(result.get("ok", True)) if isinstance(result, dict) else True
    return {"result": result}, record


def _reader(stream, q: queue.Queue) -> None:
    for line in iter(stream.readline, ""):
        q.put(line)
    q.put(None)


def _cut(text: str) -> str:
    cap = out_chars()
    if len(text) <= cap:
        return text
    return text[:cap] + (f"\n…[{len(text) - cap} more chars cut: print less, "
                         "or filter in the script]")


def _t_run_script(args: dict, cwd: str) -> dict:
    if os.environ.get("AIFORGE_CHAT_CODE_MODE", "off").strip().lower() in (
            "", "0", "false", "no", "off"):
        return {"ok": False, "error": "run_script is turned off "
                "(AIFORGE_CHAT_CODE_MODE=off): use the read tools directly",
                "calls": [], "n_calls": 0}
    code = str((args or {}).get("code") or "")
    why = check_script(code)
    if why:
        return {"ok": False, "error": why, "calls": [], "n_calls": 0}
    kw = {"preexec_fn": _limits} if os.name == "posix" else {}
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", _RUNNER], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", cwd=cwd or None, env=_child_env(), **kw)
    except OSError as exc:
        return {"ok": False, "error": f"could not start the script: {exc}",
                "calls": [], "n_calls": 0}
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_reader, args=(proc.stdout, lines), daemon=True).start()
    calls: list[dict] = []
    deadline = time.monotonic() + wall_s()
    done = None
    error = None
    try:
        proc.stdin.write(json.dumps({
            "code": code, "tools": {k: list(v) for k, v in SCRIPT_TOOLS.items()},
            "imports": sorted(ALLOWED_IMPORTS), "builtins": list(SAFE_BUILTINS),
        }) + "\n")
        proc.stdin.flush()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                error = f"time limit: the script ran over {wall_s()}s"
                break
            try:
                line = lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                error = error or "the script ended without a result"
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "done" in msg:
                done = msg["done"]
                break
            if "call" in msg:
                if len(calls) >= max_calls():
                    reply = {"refused": f"call limit: at most {max_calls()} tool calls per script"}
                    calls.append({"tool": msg.get("call"), "ok": False,
                                  "refused": reply["refused"]})
                else:
                    reply, record = _run_inner(str(msg.get("call")), msg.get("args"), cwd)
                    calls.append(record)
                proc.stdin.write(json.dumps(reply, default=str) + "\n")
                proc.stdin.flush()
    except (BrokenPipeError, OSError) as exc:
        error = error or f"the script stopped: {exc}"
    finally:
        if proc.poll() is None:
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
    out = {"calls": calls, "n_calls": len(calls)}
    if done is not None:
        out["ok"] = bool(done.get("ok"))
        out["output"] = _cut(str(done.get("output") or ""))
        if done.get("error"):
            out["error"] = done["error"]
    else:
        out["ok"] = False
        out["error"] = error or "the script did not finish"
    if not out.get("output") and out["ok"]:
        out["output"] = "(the script printed nothing: print what you need)"
    return out
