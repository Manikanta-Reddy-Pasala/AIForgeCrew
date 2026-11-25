"""run_script: several reads in one model call.

The local model asks for one tool call per reply, so a turn that reads ten
things costs ten model calls, each re-reading the whole prompt. With
``run_script`` the model writes a short Python script that calls the read
tools as functions (``t.grep(...)``, ``t.read_lines(...)``), loops and filters
in code, and prints only what it needs: one model call, and only the printed
text comes back.

Two layers keep a script to reading:

1. **The operating system.** The child runs with no file writes, no program
   execution and no TCP: Landlock on Linux (also inside Docker), a
   ``sandbox-exec`` profile on macOS. Where neither is available the tool
   refuses to run, unless the whole AIForge box is the sandbox
   (``AIFORGE_SANDBOX=1``) or the operator turned the check off
   (``AIFORGE_CHAT_SCRIPT_SANDBOX=off``).
2. **The language.** Plain Python for reading: ``import re`` / ``json`` /
   ``collections`` / ``itertools`` / ``math`` / ``os`` gives ready-made
   namespaces (functions and types only; a real module leads to ``sys``
   through its own attributes), ``open(path)`` reads a file through the
   file_read tool, ``os.listdir`` / ``os.path.exists`` go through list_dir.
   No other import, no classes, no ``exec``/``eval``/``getattr``, no name or
   attribute starting with ``_``, no frame attributes, no ``.format`` but on a
   literal whose fields are plain (``"{}: {name}".format(...)``).

Every ``t.<tool>`` call goes back to this process over the child's
stdin/stdout and runs through ``_invoke_tool``, as a direct call does. Only the
read tools in :data:`SCRIPT_TOOLS` are offered, only when the tool policy allows
them outright and no PreToolUse hook watches them; anything else is refused
with "call it directly". There is no shell: the read tools cover grep, find,
file and git reads.

Limits: :func:`max_calls` tool calls (the script is stopped at the limit),
:func:`wall_s` seconds (no call starts after that; one already running is not
cut short), :func:`out_chars` printed characters.

Off unless ``AIFORGE_CHAT_CODE_MODE`` is ``on`` or ``auto``; ``auto`` offers it
only to a model driven through native tool calling.
"""
from __future__ import annotations

import ast
import contextlib
import json
import os
import queue
import re
import shutil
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
    # served here, not chat tools: os.walk in one call (see _walk_tree) and
    # Java dependency classes read from jars (_java_deps)
    "walk_tree": ("path",),
    "dep_find": ("name", "path"),
    "dep_class": ("name", "path"),
}
#: Script tools this module serves itself (no TOOLS entry); each is judged by
#: the tool policy as the chat tool named here.
_INTERNAL = {"walk_tree": "list_dir", "dep_find": "list_dir", "dep_class": "file_read"}
#: Most entries one walk_tree call returns.
_MAX_WALK = 3000

#: What `import` may name: each maps to a ready-made namespace in the child.
PROVIDED_MODULES = frozenset({"re", "json", "collections", "itertools", "math", "os",
                              "lib", "t"})

#: Names a script may not use at all (most are not given to it anyway; naming
#: them here turns a NameError into a clear message before anything runs).
BANNED_NAMES = frozenset({
    "exec", "eval", "compile", "globals", "locals", "vars", "getattr",
    "setattr", "delattr", "hasattr", "input", "breakpoint", "help",
    "memoryview", "exit", "quit", "dir", "type", "object", "super",
    "classmethod", "staticmethod", "property",
})

#: Attributes that lead from a value to a frame, code, globals or a module, or
#: read an attribute by name (``"{0.x}".format``); none starts with "_".
BANNED_ATTRS = frozenset({
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await",
    "ag_frame", "ag_code", "ag_await", "f_back", "f_globals", "f_locals",
    "f_builtins", "f_code", "tb_frame", "tb_next", "func_globals", "func_code",
    "mro", "format", "format_map",
})

#: Builtins the child hands the script.
SAFE_BUILTINS = (
    "abs", "all", "any", "ascii", "bin", "bool", "bytes", "callable", "chr",
    "dict", "divmod", "enumerate", "filter", "float", "frozenset", "hash", "hex",
    "int", "isinstance", "iter", "len", "list", "map", "max", "min", "next",
    "oct", "ord", "pow", "print", "range", "repr", "reversed", "round", "set",
    "slice", "sorted", "str", "sum", "tuple", "zip",
    "Exception", "ValueError", "KeyError", "IndexError", "TypeError",
    "StopIteration", "RuntimeError", "LookupError", "ZeroDivisionError",
    "OSError", "FileNotFoundError", "PermissionError", "IsADirectoryError",
    "AttributeError", "ImportError",
)

#: Most results a script may ask one tool call for.
_MAX_LIMIT = 500
#: Most resident memory a script may use where RLIMIT_AS does not work.
_MAX_RSS_MB = 1024
#: Seconds a stopped script gets to send what it printed.
_GRACE_S = 3.0

#: Folders a script may not read or search: the server's own state, devices,
#: and known credential locations. A deny-list, so not every secret anywhere:
#: direct read tools are not limited this way; a script is, because the model
#: sees only a summary of its calls.
_PRIVATE_FIXED = ("/proc", "/sys", "/dev", "/run/secrets", "/var/run/secrets",
                  "/etc/shadow", "/etc/gshadow", "/etc/sudoers", "/etc/ssl/private")
#: Path pieces refused wherever they appear (any user's home, a repo, /root).
_PRIVATE_SEGMENTS = (".ssh", ".aws", ".gnupg", ".kube", ".docker", ".azure",
                     ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".claude",
                     ".codex", ".aiforge", ".config/gcloud", ".config/gh")
#: File names refused wherever they appear.
_PRIVATE_NAMES = re.compile(
    r"^(\.env(\..*)?|.*\.(pem|key|p12|pfx|keystore|jks)|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?"
    r"|credentials(\.json)?|\.htpasswd)$", re.I)


#: Working folders inside AIForge's own state that a chat reads and writes.
_PUBLIC_IN_CONFIG = ("chat-workspaces", "chat-worktrees")
#: Tools that walk a whole folder: refused when that folder holds a private one.
_RECURSIVE = frozenset({"grep", "find", "code_search", "codegraph_query",
                        "codegraph_explore", "walk_tree"})


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def max_calls() -> int:
    """Tool calls one script may make. Each is a quick read in this process
    (no model call); the limit only stops a runaway loop, the wall clock and
    the output cap bound the cost. 30 stopped 15 of 52 recorded scripts that
    walked a tree and opened its files."""
    return _env_int("AIFORGE_CHAT_SCRIPT_MAX_CALLS", 150)


def wall_s() -> int:
    return _env_int("AIFORGE_CHAT_SCRIPT_WALL_S", 60)


def out_chars() -> int:
    return _env_int("AIFORGE_CHAT_SCRIPT_OUT_CHARS", 8000)


def _max_line() -> int:
    """Longest protocol line the parent reads; a longer one stops the script."""
    return max(4 * 1024 * 1024, out_chars() * 8)


def _mode() -> str:
    return os.environ.get("AIFORGE_CHAT_CODE_MODE", "off").strip().lower()


def code_mode_on(native: bool = True) -> bool:
    """``AIFORGE_CHAT_CODE_MODE``: ``off`` (default), ``on``, or ``auto``
    (offered only when the model is driven through native tool calling)."""
    mode = _mode()
    if mode in ("1", "true", "yes", "on"):
        return True
    return mode == "auto" and bool(native)


_SIMPLE_FIELD = re.compile(r"^\w*$")


def _plain_format(node) -> bool:
    """``"...".format(...)`` on a literal whose fields are only positions or
    names (``{}``, ``{0}``, ``{name:>8}``): no ``{0.attr}`` or ``{0[key]}``,
    which read attributes past the checks below."""
    import string
    if not (isinstance(node, ast.Attribute) and node.attr == "format"
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
        return False
    try:
        fields = list(string.Formatter().parse(node.value.value))
    except ValueError:
        return False
    for _text, field, spec, _conv in fields:
        if field is not None and not _SIMPLE_FIELD.match(field):
            return False
        if spec and "{" in spec:
            return False
    return True


def check_script(code: str) -> str | None:
    """Why the script may not run, or None. Checked before any process starts."""
    if not code.strip():
        return "empty script: pass Python source in `code`"
    try:
        tree = ast.parse(code, "<script>", "exec")
    except SyntaxError as exc:
        return f"syntax error line {exc.lineno}: {exc.msg}"
    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        if isinstance(node, ast.Import):
            bad = [a.name for a in node.names
                   if a.name.split(".")[0] not in PROVIDED_MODULES]
            if bad:
                return (f"line {line}: import {bad[0]} is not available in a script; "
                        f"you can import {', '.join(sorted(PROVIDED_MODULES))}, read "
                        "files with open(path) and call the t.* tools")
        if isinstance(node, ast.ImportFrom) and (
                node.level or (node.module or "").split(".")[0] not in PROVIDED_MODULES):
            return (f"line {line}: from {node.module} import ... is not available; "
                    f"you can import {', '.join(sorted(PROVIDED_MODULES))}")
        if isinstance(node, ast.ClassDef):
            return f"line {line}: no classes in a script; use dicts and functions"
        if isinstance(node, getattr(ast, "Match", ())):
            return f"line {line}: no match statements in a script; use if/elif"
        if isinstance(node, ast.ExceptHandler) and node.name \
                and node.name != "_" and node.name.startswith("_"):
            return f"line {line}: a name may not start with '_'"
        if isinstance(node, (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor,
                             ast.AsyncWith)):
            return f"line {line}: no async code in a script"
        if isinstance(node, ast.FunctionDef) and node.name.startswith("_"):
            return f"line {line}: a function name may not start with '_'"
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return f"line {line}: global/nonlocal are not available in a script"
        if isinstance(node, ast.Name) and (node.id in BANNED_NAMES or (
                node.id != "_" and node.id.startswith("_"))):
            return (f"line {line}: `{node.id}` is not available in a script; "
                    "read files with t.read_lines / t.file_read")
        if isinstance(node, ast.Attribute) and (
                node.attr.startswith("_")
                or (node.attr in BANNED_ATTRS and not _plain_format(node))):
            return f"line {line}: `.{node.attr}` is not available in a script"
        if isinstance(node, ast.arg) and node.arg != "_" and node.arg.startswith("_"):
            return f"line {line}: a parameter name may not start with '_'"
        if isinstance(node, ast.keyword) and (node.arg or "").startswith("_"):
            return f"line {line}: a keyword may not start with '_'"
    return None


#: The child. Reads one request line, locks itself down, runs the script with
#: only ``t``, ``text`` and the provided names, and talks to the parent in JSON
#: lines: ``{"call": ...}`` out, ``{"result"|"refused": ...}`` in, and a last
#: ``{"done": ...}``. print() goes to a capped buffer, never to the pipe.
_RUNNER = r'''
import builtins, collections, heapq, itertools, json, math, os, re, sys, traceback, types
import encodings.ascii, encodings.latin_1, encodings.utf_8  # before reads are taken away

def _main():
    out, inp = sys.stdout, sys.stdin
    req = json.loads(inp.readline())
    cap = int(req["cap"])

    def send(obj):
        out.write(json.dumps(obj, default=str) + "\n")
        out.flush()

    if req["sandbox"] == "landlock":
        import ctypes, platform
        machine = platform.machine()

    def landlock():
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        abi = libc.syscall(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
        if abi < 1:
            raise OSError(ctypes.get_errno(), "Landlock is not available")
        fs = 0
        # execute, read file, read dir, every write: the script reads only
        # through t.* tools, which run in the parent.
        for bit in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12):
            fs |= 1 << bit
        if abi >= 2:
            fs |= 1 << 13          # refer (link or rename across directories)
        if abi >= 3:
            fs |= 1 << 14          # truncate
        if abi >= 5:
            fs |= 1 << 15          # ioctl on devices (a terminal, say)
        net = 3 if abi >= 4 else 0                 # TCP bind + connect
        scoped = 3 if abi >= 6 else 0              # abstract unix sockets, signals

        class Attr(ctypes.Structure):
            _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64),
                        ("scoped", ctypes.c_uint64)]
        size = 24 if abi >= 6 else 16 if abi >= 4 else 8
        attr = Attr(fs, net, scoped)
        fd = libc.syscall(444, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
        if fd < 0:
            raise OSError(ctypes.get_errno(), "landlock_create_ruleset failed")
        if libc.prctl(38, 1, 0, 0, 0) != 0:        # PR_SET_NO_NEW_PRIVS
            raise OSError(ctypes.get_errno(), "no_new_privs failed")
        if libc.syscall(446, ctypes.c_int(fd), ctypes.c_uint32(0)) != 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self failed")
        os.close(fd)

    def no_sockets():
        """seccomp: socket(), io_uring and signals to other processes fail
        with EACCES, and so does any syscall of another ABI (x32, i386).
        Landlock does not cover UDP, connecting to a unix socket file (a
        docker.sock, an ssh agent), or kill() before its ABI 6."""
        # (socket, io_uring_setup, kill, tkill, tgkill)
        arch = {"x86_64": (0xC000003E, (41, 425, 62, 200, 234)),
                "aarch64": (0xC00000B7, (198, 425, 129, 130, 131)),
                "arm64": (0xC00000B7, (198, 425, 129, 130, 131))}.get(machine)
        if arch is None:
            raise OSError("seccomp filter: unknown architecture")
        audit, denied = arch

        class Filter(ctypes.Structure):
            _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8),
                        ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]

        class Prog(ctypes.Structure):
            _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(Filter))]
        ld, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
        allow, eacces = 0x7FFF0000, 0x00050000 | 13
        n = len(denied)
        last = 6 + n                                  # index of the final refuse
        rules = [Filter(ld, 0, 0, 4),                 # 0 arch
                 Filter(jeq, 1, 0, audit),            # 1 ours: go to 3
                 Filter(ret, 0, 0, eacces),           # 2 another ABI: refuse
                 Filter(ld, 0, 0, 0),                 # 3 syscall number
                 Filter(jge, last - 5, 0, 0x40000000)]  # 4 x32: refuse
        for i, nr in enumerate(denied):               # 5.. listed: refuse
            rules.append(Filter(jeq, last - (5 + i) - 1, 0, nr))
        rules += [Filter(ret, 0, 0, allow),           # 5+n
                  Filter(ret, 0, 0, eacces)]          # 6+n = last
        code = (Filter * len(rules))(*rules)
        prog = Prog(len(rules), code)
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(38, 1, 0, 0, 0) != 0:        # PR_SET_NO_NEW_PRIVS
            raise OSError(ctypes.get_errno(), "no_new_privs failed")
        if libc.prctl(22, 2, ctypes.byref(prog), 0, 0) != 0:   # SECCOMP_MODE_FILTER
            raise OSError(ctypes.get_errno(), "seccomp filter failed")

    try:
        import resource, signal
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
        resource.setrlimit(resource.RLIMIT_CPU, (req["cpu_s"], req["cpu_s"]))
    except Exception:
        pass
    for limit in ("RLIMIT_AS", "RLIMIT_DATA"):
        try:
            import resource
            resource.setrlimit(getattr(resource, limit), (1 << 30, 1 << 30))
        except Exception:
            pass
    if req["sandbox"] == "landlock":
        try:
            landlock()
            no_sockets()
        except Exception as exc:
            if not req["sandbox_optional"]:
                send({"done": {"ok": False, "sandbox_failed": True,
                               "error": "no OS sandbox for the script (%s)" % exc}})
                return

    class Refused(Exception):
        pass

    class Result(dict):
        """A tool result: a dict whose keys also read as attributes, and
        whose .text is its text (r.text, r.content, r.matches)."""
        def __getattr__(self, key):
            if key in self:
                return self[key]
            if key == "text":
                return text(self)
            raise AttributeError("this tool result has no %r; it has: %s"
                                 % (key, ", ".join(sorted(self))))

    class Stopped(BaseException):
        """A limit was reached: not caught by `except Exception`."""

    stopped = []

    def make(name, params):
        def call(*a, **kw):
            if len(a) > len(params):
                raise TypeError("t.%s takes at most %d positional args (%s)"
                                % (name, len(params), ", ".join(params)))
            for p, v in zip(params, a):
                kw.setdefault(p, v)
            if stopped:
                raise Stopped(stopped[0])
            send({"call": name, "args": kw})
            line = inp.readline()
            if not line:
                raise SystemExit(3)
            rep = json.loads(line)
            if "stop" in rep:
                stopped.append(rep["stop"])
                raise Stopped(rep["stop"])
            if "refused" in rep:
                raise Refused(rep["refused"])
            res = rep["result"]
            return Result(res) if isinstance(res, dict) else res
        return call

    t = types.SimpleNamespace(**{n: make(n, p) for n, p in req["tools"].items()})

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

    class Capped:
        def __init__(self):
            self.parts, self.size, self.dropped = [], 0, 0

        def write(self, s):
            s = str(s)
            room = max(0, cap - self.size)
            if room:
                self.parts.append(s[:room])
                self.size += min(len(s), room)
            self.dropped += max(0, len(s) - room)
            return len(s)

        def flush(self):
            pass

        def value(self):
            return "".join(self.parts)

    t.text = text                     # the model also writes t.text(r)
    buf = Capped()
    ns = types.SimpleNamespace
    import posixpath

    def read_text(path):
        try:
            got = t.file_read(path=str(path), full=True)
        except Refused as exc:
            raise PermissionError(str(exc))
        if not isinstance(got, dict):
            raise OSError("could not read %s" % path)
        if got.get("is_dir"):
            raise IsADirectoryError(str(path))
        if got.get("ok") is False:
            raise FileNotFoundError(str(got.get("error") or path))
        if "content" in got:
            return got["content"]
        return text(got)

    def script_open(path, mode="r", *args, **kwargs):
        """Read-only open(): the file is read through the file_read tool."""
        if any(ch in str(mode) for ch in "wax+"):
            raise PermissionError("a script cannot write files; make edits with "
                                  "the edit tools after the script")
        import io
        data = read_text(path)
        return io.BytesIO(data.encode("utf-8")) if "b" in str(mode) else io.StringIO(data)

    def listdir(path="."):
        try:
            got = t.list_dir(path=str(path))
        except Refused as exc:
            raise PermissionError(str(exc))
        if not isinstance(got, dict) or got.get("ok") is False:
            raise FileNotFoundError(str((got or {}).get("error") or path))
        return [str(e).rstrip("/") for e in got.get("entries") or []]

    def entry(path):
        parent, name = posixpath.split(posixpath.normpath(str(path)))
        try:
            entries = t.list_dir(path=parent or ".").get("entries") or []
        except Exception:
            return None
        for e in entries:
            if str(e).rstrip("/") == name:
                return "dir" if str(e).endswith("/") else "file"
        return None

    def walk(top=".", topdown=True, onerror=None, followlinks=False):
        try:
            got = t.walk_tree(path=str(top))
        except Refused as exc:
            raise PermissionError(str(exc))
        if not got.get("ok"):
            raise FileNotFoundError(str(got.get("error") or top))
        for rel, dirs, files in got.get("tree") or []:
            yield (str(top) if rel == "." else posixpath.join(str(top), rel), dirs, files)

    def no_shell(*args, **kwargs):
        raise PermissionError("a script has no shell (os.system, os.popen, "
                              "subprocess): read with open(), os.walk and the t.* "
                              "tools here, and run commands with the run_command "
                              "tool outside the script")

    os_ns = ns(
        path=ns(join=posixpath.join, basename=posixpath.basename,
                dirname=posixpath.dirname, splitext=posixpath.splitext,
                normpath=posixpath.normpath, isabs=posixpath.isabs,
                expanduser=posixpath.expanduser,
                split=posixpath.split, relpath=posixpath.relpath,
                exists=lambda p: entry(p) is not None,
                isfile=lambda p: entry(p) == "file",
                isdir=lambda p: entry(p) == "dir"),
        listdir=listdir, walk=walk, getcwd=os.getcwd, sep="/", linesep="\n",
        system=no_shell, popen=no_shell, spawnl=no_shell, execv=no_shell,
        remove=no_shell, unlink=no_shell, rename=no_shell, makedirs=no_shell,
        mkdir=no_shell, environ={})
    names = {
        "t": t, "text": text, "math": math, "itertools": itertools,
        "re": ns(search=re.search, match=re.match, fullmatch=re.fullmatch,
                 findall=re.findall, finditer=re.finditer, sub=re.sub,
                 subn=re.subn, split=re.split, compile=re.compile, escape=re.escape,
                 I=int(re.I), IGNORECASE=int(re.I), M=int(re.M),
                 MULTILINE=int(re.M), S=int(re.S), DOTALL=int(re.S)),
        "json": ns(loads=json.loads, dumps=json.dumps),
        "collections": ns(Counter=collections.Counter,
                          defaultdict=collections.defaultdict,
                          deque=collections.deque,
                          OrderedDict=collections.OrderedDict),
        "os": os_ns,
    }

    def script_import(name, globals=None, locals=None, fromlist=(), level=0):
        root = name.split(".")[0]
        if level or root not in names or root in ("text", "keep"):
            raise ImportError("import %s is not available in a script" % name)
        return names[root]

    safe = {k: getattr(builtins, k) for k in req["builtins"]}
    # (a test that hands the child the real ones keeps them: it checks the
    # OS layer on its own)
    safe.setdefault("open", script_open)
    safe.setdefault("__import__", script_import)
    if req.get("lib"):
        # the helper library: our own code, run on the script's names
        lib_g = dict(names, __builtins__=safe, __name__="lib", posixpath=posixpath,
                     Result=Result)
        exec(compile(req["lib"], "<lib>", "exec"), lib_g)
        for helper in req.get("saved") or []:
            try:      # kept helpers, checked like scripts when loaded
                exec(compile(helper["source"], "<lib>", "exec"), lib_g)
            except Exception:
                pass
        names["lib"] = ns(**{k: v for k, v in lib_g.items()
                             if callable(v) and not k.startswith("_")
                             and k not in names and k not in ("posixpath", "Result")})
        lib_g["lib"] = names["lib"]

    kept = []

    def keep(fn):
        """Save this function for later scripts as lib.<name> (if the script
        succeeds and it has a docstring and stands alone)."""
        name = fn if isinstance(fn, str) else getattr(fn, "__name__", "")
        if name and name not in kept:
            kept.append(name)
    names["keep"] = keep
    g = dict(names, __builtins__=safe, __name__="__script__")
    code = compile(req["code"], "<script>", "exec")
    sys.stdout = sys.stderr = buf
    status = {"ok": True}
    try:
        exec(code, g)
    except SystemExit:
        raise
    except BaseException as exc:
        tb = [f for f in traceback.extract_tb(exc.__traceback__)
              if f.filename in ("<script>", "<lib>")]
        where = ""
        if tb:
            where = (" (line %d)" % tb[-1].lineno if tb[-1].filename == "<script>"
                     else " (in lib, line %d)" % tb[-1].lineno)
        if isinstance(exc, Stopped):
            status = {"ok": False, "error": str(exc)[:2000]}
        else:
            status = {"ok": False,
                      "error": ("%s: %s" % (type(exc).__name__, exc))[:2000] + where}
    status["output"] = buf.value()
    status["dropped"] = buf.dropped
    status["kept"] = kept
    send({"done": status})

_main()
'''


def _sandbox() -> tuple[list[str], str, bool] | str:
    """``(command prefix, sandbox the child sets up, may run without it)``, or
    why a script cannot run on this machine."""
    setting = os.environ.get("AIFORGE_CHAT_SCRIPT_SANDBOX", "auto").strip().lower()
    boxed = os.environ.get("AIFORGE_SANDBOX", "").strip() == "1"
    if setting in ("off", "0", "false", "no", "none"):
        return [], "none", True
    if sys.platform.startswith("linux"):
        return [], "landlock", boxed
    if sys.platform == "darwin":
        exe = shutil.which("sandbox-exec")
        if exe:
            return [exe, "-p", _macos_profile()], "none", True
    if boxed:
        return [], "none", True
    return ("run_script needs an OS sandbox (Landlock on Linux, sandbox-exec on "
            "macOS) or AIFORGE_SANDBOX=1; read with the read tools instead")


def _macos_profile() -> str:
    """Deny by default: read files, run this one interpreter, nothing else
    (no writes but /dev/null, no network, no other process, no Apple events
    or Launch Services, no look at other processes)."""
    def quoted(path: str) -> str:
        return os.path.realpath(path).replace("\\", "\\\\").replace('"', '\\"')
    exes = {quoted(sys.executable)}
    base_exe = getattr(sys, "_base_executable", None)
    if base_exe:
        exes.add(quoted(base_exe))
    allow_exec = "".join(f'(allow process-exec (literal "{e}"))' for e in sorted(exes))
    # A framework build (Homebrew, python.org) re-executes its Python.app.
    app = os.path.join(sys.base_prefix, "Resources", "Python.app")
    if os.path.isdir(app):
        allow_exec += f'(allow process-exec (subpath "{quoted(app)}"))'
    home = os.path.expanduser("~")
    deny_read = "".join(
        f'(deny file-read* (subpath "{quoted(os.path.join(home, seg))}"))'
        for seg in _PRIVATE_SEGMENTS)
    deny_read += "".join(f'(deny file-read* (subpath "{quoted(r)}"))'
                         for r in ("/etc/ssl/private", "/private/var/db/sudo"))
    return ("(version 1)(deny default)"
            "(allow file-read*)"
            f"{deny_read}"
            "(allow file-write* (literal \"/dev/null\"))"
            "(allow file-ioctl (literal \"/dev/null\"))"
            f"{allow_exec}"
            "(allow process-info* (target self))"
            "(allow signal (target self))"
            "(allow sysctl-read)"
            "(allow mach-lookup (global-name \"com.apple.system.opendirectoryd.libinfo\"))")


def _child_env() -> dict:
    """No secrets in the child: only what Python needs to start."""
    env = {"PATH": os.environ.get("PATH", ""), "LANG": os.environ.get("LANG", "C.UTF-8"),
           "HOME": os.path.expanduser("~")}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
    return env


def _norm(path: str) -> str:
    p = os.path.realpath(path)
    return p.casefold() if sys.platform == "darwin" else p


def _private_roots() -> list[str]:
    roots = list(_PRIVATE_FIXED)
    home = os.path.expanduser("~")
    roots += [os.path.join(home, h) for h in _PRIVATE_SEGMENTS]
    try:
        from aiforge_core.config.paths import config_dir
        from aiforge_core.config.secure_store import security_dir
        roots += [str(config_dir()), str(security_dir())]
    except Exception:  # noqa: BLE001 — the fixed list still applies
        pass
    return sorted({_norm(r) for r in roots})


def _strings(value, out: list) -> bool:
    """Every string in an argument value (list items, dict keys and values);
    False when the value holds something a script tool never takes."""
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, (list, tuple)):
        return all(_strings(v, out) for v in value)
    elif isinstance(value, dict):
        return all(_strings(k, out) and _strings(v, out) for k, v in value.items())
    elif not (value is None or isinstance(value, (bool, int, float))):
        return False
    return True


def _public_roots() -> list[str]:
    try:
        from aiforge_core.config.paths import config_dir
        return [_norm(os.path.join(str(config_dir()), d)) for d in _PUBLIC_IN_CONFIG]
    except Exception:  # noqa: BLE001
        return []


def _bases(cwd: str) -> list[str]:
    bases = [cwd or "."]
    try:
        from .._shell import _workspace_root
        root = _workspace_root()
        if root is not None:
            bases.append(str(root))
    except Exception:  # noqa: BLE001
        pass
    return bases


def _private_piece(path: str) -> bool:
    """A credential folder or file named anywhere in the path."""
    low = path.casefold()
    parts = low.split("/")
    for seg in _PRIVATE_SEGMENTS:
        seg_parts = seg.casefold().split("/")
        n = len(seg_parts)
        if any(parts[i:i + n] == seg_parts for i in range(len(parts) - n + 1)):
            return True
    return bool(parts and _PRIVATE_NAMES.match(parts[-1] or ""))


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _path_refusal(name: str, args: dict, cwd: str) -> str | None:
    """Why the paths in one call may not be read from a script, or None.

    Every string in the arguments that could be a path is checked, split the
    way read_files splits a ``paths`` string, resolved against the session
    folder and the workspace root (grep and find search from the root),
    with ``~`` expanded or not."""
    found: list[str] = []
    if not _strings(args, found):
        return "script tool arguments must be text, numbers or lists of them"
    roots = _private_roots()
    public = _public_roots()
    bases = _bases(cwd)
    pieces: set[str] = set()
    for text in found:
        for piece in [text, *re.split(r"[,\n]+", text)]:
            piece = piece.strip()
            if piece:
                pieces.add(piece)
    resolved: set[str] = set()
    for piece in pieces:
        for cand in {piece, os.path.expanduser(piece)}:
            for base in bases:
                resolved.add(_norm(os.path.join(base, cand)))
    if name in _RECURSIVE and not (args.get("path") or args.get("paths")):
        resolved |= {_norm(b) for b in bases}      # a search with no path
    for path in resolved:
        if any(_inside(path, ok) for ok in public):
            continue
        if _private_piece(path):
            return ("a script may not read credential files or folders "
                    "(.ssh, .aws, .env, keys, ...)")
        for root in roots:
            if _inside(path, root):
                return ("a script may not read the server's private folders "
                        "(/proc, /sys, /dev, credentials, AIForge's own state)")
            if name in _RECURSIVE and _inside(root, path):
                return (f"{name} from a script may not search a folder that holds "
                        "credentials or system folders: give a narrower path")
    return None


def _refusal(name: str, args: dict, cwd: str) -> str | None:
    """Why one call from a script may not run here, or None."""
    from aiforge_core.runtime import hooks
    from aiforge_core.runtime.tools import tool_policy

    from .._registry import TOOLS
    if name not in SCRIPT_TOOLS or (name not in TOOLS and name not in _INTERNAL):
        return f"t.{name} is not a script tool"
    why = _path_refusal(name, args, cwd)
    if why:
        return why
    try:
        if tool_policy.decide(_INTERNAL.get(name, name), args)["policy"] != tool_policy.ALLOW:
            return (f"{name} with these arguments needs approval: "
                    "call it directly, not from a script")
    except Exception:  # noqa: BLE001 — unsure: do not run it here
        return f"{name} could not be checked: call it directly"
    if hooks.has_matching("PreToolUse", _INTERNAL.get(name, name), cwd):
        return f"a hook watches {name}: call it directly"
    return None


def _walk_tree(args: dict, cwd: str) -> dict:
    """os.walk for a script in one call: ``[dir, subdirs, files]`` rows with
    dirs relative to ``path``, build and VCS folders skipped, symlinked
    folders not followed, at most :data:`_MAX_WALK` names."""
    from .._shell import _resolve
    from ._grep_walk import _SKIP_DIRS
    try:
        top = _resolve(cwd, str(args.get("path") or "."))
    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}
    if not top.is_dir():
        return {"ok": False, "error": f"not a directory: {args.get('path')}"}
    rows, count = [], 0
    for root, dirs, files in os.walk(top):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        rel = os.path.relpath(root, top)
        rows.append([rel, list(dirs), sorted(files)])
        count += len(dirs) + len(files)
        if count >= _MAX_WALK:
            return {"ok": True, "tree": rows, "truncated": True}
    return {"ok": True, "tree": rows, "truncated": False}


def _run_inner(name: str, args, cwd: str) -> tuple[dict, dict]:
    """``(reply_to_child, record)`` for one tool call from the script."""
    from .._registry import TOOLS
    from .._turn._tool_dispatch import _invoke_tool
    if not isinstance(args, dict):
        args = {}
    record = {"tool": name, "args": args}
    why = _refusal(name, args, cwd)
    if why:
        record.update(ok=False, refused=why)
        return {"refused": why}, record
    call_args = json.loads(json.dumps(args, default=str))
    for key in ("limit", "top_k", "max_results", "max_count"):
        if key in call_args:
            try:
                call_args[key] = max(1, min(int(call_args[key]), _MAX_LIMIT))
            except (TypeError, ValueError):
                call_args.pop(key)
    if name == "walk_tree":
        result = _walk_tree(call_args, cwd)
    elif name in ("dep_find", "dep_class"):
        from . import _java_deps
        try:
            result = getattr(_java_deps, name)(call_args, cwd)
        except Exception as exc:  # noqa: BLE001 — a bad jar never stops the script
            result = {"ok": False, "error": f"{name} failed: {exc}"}
    else:
        result = _invoke_tool(TOOLS[name], name, call_args, cwd)
    record["ok"] = bool(result.get("ok", True)) if isinstance(result, dict) else True
    return {"result": result}, record


def _reader(stream, q: queue.Queue) -> None:
    limit = _max_line()
    while True:
        line = stream.readline(limit)
        if not line:
            break
        if not line.endswith("\n"):
            if len(line) >= limit:
                q.put(OverflowError("a line from the script was too long"))
            break
        q.put(line)
    q.put(None)


def _send(proc, obj, timeout: float) -> bool:
    """Write one line to the child; False when it did not take it in time."""
    data = json.dumps(obj, default=str) + "\n"
    done = threading.Event()
    failed: list = []

    def write():
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            failed.append(exc)
        done.set()

    threading.Thread(target=write, daemon=True).start()
    return done.wait(max(1.0, timeout)) and not failed


def _summary(calls: list[dict]) -> str:
    ran = [c for c in calls if not c.get("refused")]
    counts: dict = {}
    for c in ran:
        counts[c["tool"]] = counts.get(c["tool"], 0) + 1
    parts = [f"{n}×{k}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    refused = len(calls) - len(ran)
    failed = sum(1 for c in ran if not c.get("ok"))
    tail = (f", {failed} failed" if failed else "") + (f", {refused} refused" if refused else "")
    return f"{len(ran)} tool calls ({', '.join(parts) or 'none'}){tail}"


def _fail(msg: str) -> dict:
    return {"ok": False, "error": msg, "calls": [], "n_calls": 0, "n_reads": 0}


def _clean(text: str) -> str:
    """A lone surrogate in printed text breaks JSON encoders downstream."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _rss_mb(pid: int) -> int:
    """Resident memory of the child in MB (macOS has no working RLIMIT_AS)."""
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        return int(out or 0) // 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def _talk(proc, cwd: str) -> tuple[dict | None, str | None, list[dict]]:
    """Serve the child's tool calls until it is done or a limit is hit. At the
    call limit, or a call asked for after the deadline, the child is told to
    stop and gets a moment to send what it printed; a script that computes
    past the deadline without calling a tool is killed."""
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_reader, args=(proc.stdout, lines), daemon=True).start()
    calls: list[dict] = []
    deadline = time.monotonic() + wall_s()
    stop: str | None = None
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None, stop or f"time limit: the script ran over {wall_s()}s", calls
        try:
            line = lines.get(timeout=min(left, 1.0))
        except queue.Empty:
            if sys.platform == "darwin" and _rss_mb(proc.pid) > _MAX_RSS_MB:
                return None, f"memory limit: the script used over {_MAX_RSS_MB} MB", calls
            continue
        if line is None:
            return None, stop or "the script ended without a result", calls
        if isinstance(line, Exception):
            return None, str(line), calls
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if isinstance(msg.get("done"), dict):
            return msg["done"], None, calls
        if "call" not in msg:
            continue
        if stop is None and len(calls) >= max_calls():
            stop = f"call limit: at most {max_calls()} tool calls per script"
        elif stop is None and time.monotonic() >= deadline - _GRACE_S:
            stop = f"time limit: the script ran over {wall_s()}s"
        if stop is not None:
            deadline = min(deadline, time.monotonic() + _GRACE_S)
            if not _send(proc, {"stop": stop}, _GRACE_S):
                return None, stop, calls
            continue
        reply, record = _run_inner(str(msg.get("call")), msg.get("args"), cwd)
        calls.append(record)
        if not _send(proc, reply, deadline - time.monotonic()):
            return None, "the script stopped reading its results", calls
        if time.monotonic() >= deadline - _GRACE_S:
            # a slow call ran into the limit: the next call stops the script,
            # and it has the grace period to send what it printed
            stop = f"time limit: the script ran over {wall_s()}s"
            deadline = time.monotonic() + _GRACE_S


def _saved_helpers() -> list[dict]:
    try:
        from ._script_store import load
        return [{"name": h["name"], "source": h["source"]} for h in load()]
    except Exception:  # noqa: BLE001 — a broken store never stops a script
        return []


def _lib_source() -> str:
    """script_lib.py's source, sent to the child as ``lib`` ("" if missing)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "script_lib.py")
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def _t_run_script(args: dict, cwd: str) -> dict:
    if _mode() in ("", "0", "false", "no", "off"):
        return _fail("run_script is turned off (AIFORGE_CHAT_CODE_MODE=off): "
                     "use the read tools directly")
    code = str((args or {}).get("code") or "")
    why = check_script(code)
    if why:
        return _fail(why)
    box = _sandbox()
    if isinstance(box, str):
        return _fail(box)
    prefix, kind, optional = box
    try:
        proc = subprocess.Popen(
            [*prefix, sys.executable, "-I", "-B", "-c", _RUNNER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", cwd=cwd or None, env=_child_env(),
            start_new_session=(os.name == "posix"))
    except OSError as exc:
        return _fail(f"could not start the script: {exc}")
    done, error, calls = None, None, []
    try:
        if _send(proc, {
            "code": code, "tools": {k: list(v) for k, v in SCRIPT_TOOLS.items()},
            "builtins": list(SAFE_BUILTINS), "cap": out_chars() + 1,
            "lib": _lib_source(), "saved": _saved_helpers(),
            "sandbox": kind, "sandbox_optional": optional, "cpu_s": wall_s() + 5,
        }, 10):
            done, error, calls = _talk(proc, cwd)
        else:
            error = "the script did not start"
    finally:
        if proc.poll() is None:
            try:            # the child leads its own session: take it all
                os.killpg(proc.pid, 9) if os.name == "posix" else proc.kill()
            except OSError:
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
        for pipe in (proc.stdin, proc.stdout):
            with contextlib.suppress(OSError, ValueError):
                pipe.close()
    out: dict = {"n_calls": len(calls),
                 "n_reads": sum(1 for c in calls if not c.get("refused")),
                 "summary": _summary(calls)}
    if done is None:
        if prefix and proc.returncode not in (None, 0, -9) and not calls:
            error = f"sandbox-exec failed (exit {proc.returncode}): {error}"
        out.update(ok=False, error=error or "the script did not finish")
    else:
        out["ok"] = bool(done.get("ok"))
        printed = _clean(str(done.get("output") or ""))
        cap = out_chars()
        dropped = int(done.get("dropped") or 0) + max(0, len(printed) - cap)
        printed = printed[:cap]
        if dropped:
            printed += f"\n…[{dropped} more chars cut: print less, or filter in the script]"
        if not printed and out["ok"]:
            printed = "(the script printed nothing: print what you need)"
        out["output"] = printed
        if done.get("error"):
            out["error"] = _clean(str(done["error"])[:2000])
        wanted = [str(n) for n in done.get("kept") or []][:10]
        if wanted and out["ok"]:
            try:
                from ._script_store import keep as _keep
                out["kept"], out["keep_refused"] = _keep(code, wanted)
            except Exception as exc:  # noqa: BLE001
                out["kept"], out["keep_refused"] = [], [f"could not save: {exc}"]
        elif wanted:
            out["kept"], out["keep_refused"] = [], ["the script failed: nothing kept"]
    out["calls"] = calls
    return out


def render_script_result(result: dict, cap: int) -> str:
    """What the model reads after run_script: the error, the printed output,
    then one line naming the calls made (their arguments stay in the trace)."""
    parts = []
    if result.get("next_step"):
        parts.append(str(result["next_step"]))
    if result.get("error"):
        parts.append("error: " + str(result["error"]))
    if result.get("output"):
        parts.append(str(result["output"]))
    if result.get("summary"):
        parts.append("[" + str(result["summary"]) + "]")
    if result.get("kept"):
        parts.append("[kept for later scripts: "
                     + ", ".join(f"lib.{n}" for n in result["kept"]) + "]")
    if result.get("keep_refused"):
        parts.append("[not kept: " + "; ".join(result["keep_refused"]) + "]")
    body = "\n".join(parts) or json.dumps(result, ensure_ascii=False, default=str)
    return body if len(body) <= cap else body[:cap] + "\n…[cut]"
