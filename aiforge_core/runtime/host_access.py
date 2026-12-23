"""Host access for the docker sandbox: what may touch the HOST, and how.

Off by default. ``./run.sh --host-access`` (a host action; nothing inside the
box can turn it on) gives the box two ways out:

* ``docker``   the CLI, on the host's docker socket;
* ``on-host``  a shell command run on the host as the user who started run.sh,
  through ``scripts/host-bridge.py``.

A command that only reads (``docker ps``, ``on-host df -h``) runs freely. One
that changes the host needs a human's Approve, unless the user turned approvals
off for that chat, and is refused where no chat is attached (a ticket). That is
checked twice:

1. ``command_change`` reads the command text, so the chat can ask first;
2. in the box, ``docker`` and ``on-host`` are this very file run as a script
   (see the Dockerfile): they refuse a change that carries no approval, which
   covers a script or a cron job that calls docker where nobody read the text.

This stops mistakes; it is NOT a security boundary. The docker socket is
root-equivalent on a Linux host, and code in the box can open it directly.

Standard library only, no aiforge imports: the script half runs on the box's
bare system python.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import shlex
import socket
import struct
import sys

ENABLED_ENV = "AIFORGE_HOST_ACCESS"
APPROVED_ENV = "AIFORGE_HOST_APPROVED"
#: Set on a tool call's args by the approval gate only (it is dropped first).
APPROVED_KEY = "_host_approved"
TOKEN_FILE = "/run/aiforge-host-token"
DEFAULT_PORT = 18797
REAL_DOCKER = "/usr/bin/docker"
REASON = "changes the host machine"

_approved: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "aiforge_host_approved", default=False)


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "") == "1"


def set_approved(on: bool):
    """Mark what this context runs next as approved by a human (or not)."""
    return _approved.set(bool(on))


def reset_approved(token) -> None:
    _approved.reset(token)


def command_env(env: dict) -> dict:
    """``env`` for a command about to start: carries the approval, if any."""
    env.pop(APPROVED_ENV, None)
    if _approved.get():
        env[APPROVED_ENV] = "1"
    return env


def is_change(verdict: dict | None) -> bool:
    """Whether a risk/policy verdict is this module's (a notebook cell's puts
    its own words in front of the reason)."""
    return REASON in str((verdict or {}).get("reason") or "")


# ── reading a command ─────────────────────────────────────────────────────

def _segments(cmd: str) -> tuple[list[list[str]], bool] | None:
    """``cmd`` split at ``; && || | &`` into argument lists, and whether it
    writes a file or leaves something running. None = cannot tell (a
    substitution, a here-document, unbalanced quotes)."""
    if "$(" in cmd or "`" in cmd or "<(" in cmd or ">(" in cmd:
        return None
    lex = shlex.shlex(cmd.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.commenters = ""
    try:
        toks = list(lex)
    except ValueError:
        return None
    segs: list[list[str]] = [[]]
    writes = False
    i = 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if not t or set(t) - set("();<>|&"):
            segs[-1].append(t)
            continue
        if "<<" in t:
            return None
        if "<" in t or ">" in t:
            target = toks[i] if i < len(toks) else ""
            i += 1
            if segs[-1] and segs[-1][-1].isdigit():
                segs[-1].pop()                       # the 2 of 2>&1
            if ">" in t and target != "/dev/null" \
                    and not (t == ">&" and target.isdigit()):
                writes = True
            continue
        if t == "&":
            writes = True                            # left running
        segs.append([])
    return [s for s in segs if s], writes


# ── docker ────────────────────────────────────────────────────────────────

_DOCKER_READ = frozenset({"ps", "logs", "images", "inspect", "stats", "top", "port",
                          "diff", "history", "info", "version", "events", "help"})
_DOCKER_READ_SUB = {
    "container": {"ls", "list", "ps", "logs", "inspect", "stats", "top", "port", "diff"},
    "image": {"ls", "list", "inspect", "history"},
    "volume": {"ls", "list", "inspect"},
    "network": {"ls", "list", "inspect"},
    "system": {"df", "info", "events"},
    "context": {"ls", "show"},
    "compose": {"ps", "logs", "ls", "top", "images", "port", "version", "events", "stats"},
}
_COMPOSE_VALUE_FLAGS = frozenset({"-f", "--file", "-p", "--project-name", "--profile",
                                  "--env-file", "--project-directory"})


def docker_change(args: list[str]) -> str:
    """Why ``docker <args>`` is not a plain read, or ""."""
    if not args or args[-1] == "--help" or args in (["--version"], ["-v"]):
        return ""
    head, rest = args[0], args[1:]
    if head in _DOCKER_READ:
        return ""
    if head in _DOCKER_READ_SUB:
        if head == "compose":
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in _COMPOSE_VALUE_FLAGS else rest[1:]
        if not rest or rest[0] in _DOCKER_READ_SUB[head]:
            return ""
        head = f"{head} {rest[0]}"
    return f"{REASON} (docker {head})"


# ── the host's shell ──────────────────────────────────────────────────────

_SECRET = re.compile(
    r"\.ssh\b|\.aws\b|\.env\b|id_rsa|id_ed25519|credential|secret|\.pem\b|\.key\b|\.kube\b"
    r"|private.?key|netrc|npmrc|\.aiforge/security|\.config/aiforge|/shadow\b|/environ\b",
    re.IGNORECASE)
_PLAIN = frozenset({
    "ls", "pwd", "cd", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "stat", "du",
    "df", "free", "uptime", "uname", "whoami", "id", "ps", "lsof", "netstat", "which", "echo",
    "printf", "true", "nproc", "lscpu", "lsblk", "sw_vers", "vm_stat", "cut", "tr", "realpath",
    "readlink", "basename", "dirname", "jq", "md5sum", "sha256sum", "diff", "cmp", "test"})
# Commands that read unless given one of these options. Long options are
# matched by prefix: getopt also accepts them shortened.
_READ_UNLESS = {
    "find": ("-delete", "-exec", "-ok", "-fprint", "-fls"),
    "rg": ("--pre", "--hostname-bin"),
    "journalctl": ("--v", "--ro", "--fl", "--sy", "--re", "--se", "--up", "--cursor-f"),
    "sort": ("--o", "--c"),
}
_GIT_READ = frozenset({"status", "log", "diff", "show", "rev-parse", "ls-files", "blame",
                       "describe", "shortlog"})
_SYSTEMCTL_READ = frozenset({"status", "is-active", "is-enabled", "is-failed", "list-units",
                             "list-unit-files", "list-timers", "show", "cat"})


def _short_has(args: list[str], letter: str) -> bool:
    return any(re.match(r"-[A-Za-z]", a) and letter in a for a in args)


def _git_reads(args: list[str]) -> bool:
    while args and args[0] in ("-C", "--no-pager"):
        args = args[2:] if args[0] == "-C" else args[1:]
    if not args or any(a.startswith(("--ou", "--ext")) for a in args):
        return False
    sub, rest = args[0], args[1:]
    if sub in _GIT_READ:
        return True
    if sub == "branch":
        return all(a in ("-a", "-r", "-v", "-vv", "--list", "--show-current") for a in rest)
    if sub == "remote":
        return rest in ([], ["-v"])
    return sub in ("stash", "worktree") and rest[:1] == ["list"]


def _reads_only(seg: list[str]) -> bool:
    """Whether one simple command on the host only reads."""
    head, args = seg[0], seg[1:]
    if head in _PLAIN:
        return True
    if head in _READ_UNLESS:
        return not any(a.startswith(_READ_UNLESS[head]) for a in args) \
            and not (head == "sort" and _short_has(args, "o"))
    if head == "docker":
        return not docker_change(args)
    if head == "git":
        return _git_reads(args)
    if head == "systemctl":
        words = [a for a in args if not a.startswith("-")]
        return not _short_has(args, "H") and not any(a.startswith("--h") for a in args) \
            and words[:1] != [] and words[0] in _SYSTEMCTL_READ
    if head == "date":
        return all(a.startswith("+") or a in ("-u", "-R") for a in args)
    if head == "hostname":
        return all(a in ("-f", "-i", "-I", "-s") for a in args)
    if head == "ss":
        return not _short_has(args, "K") and not any(a.startswith("--k") for a in args)
    if head == "nvidia-smi":
        return all(a in ("-L", "-q") or a.startswith(("--query", "--format")) for a in args)
    return False


def host_change(cmd: str) -> str:
    """Why ``cmd``, run in the host's shell, is not a plain read, or ""."""
    parsed = _segments(cmd)
    if parsed is None:
        return f"{REASON} (a command too complex to check)"
    segs, writes = parsed
    if writes:
        return f"{REASON} (writes a file or leaves a process running)"
    for seg in segs:
        if not _reads_only(seg):
            return f"{REASON} (runs `{os.path.basename(seg[0])}` on the host)"
    if _SECRET.search(cmd):
        return f"{REASON} or reads its credentials (names a credentials file)"
    return ""


def _on_host_args(args: list[str]) -> tuple[str, str]:
    """``on-host [--cwd DIR] <command…>`` → (cwd, command); like ssh, several
    words are joined with spaces."""
    cwd = ""
    if args[:1] == ["--cwd"]:
        cwd, args = (args[1] if len(args) > 1 else ""), args[2:]
    return cwd, " ".join(args)


# ── a command typed in the box ────────────────────────────────────────────

_MENTION = re.compile(r"\bdocker\b|\bon-host\b|" + APPROVED_ENV + "|" + re.escape(TOKEN_FILE))
_BYPASS = re.compile(r"docker\.sock\b|" + APPROVED_ENV + "|" + re.escape(TOKEN_FILE))
_WRAPPERS = frozenset({"sudo", "env", "command", "exec", "time", "nohup", "nice", "timeout"})
_RUNS_ITS_ARGS = frozenset({"xargs", "eval", "watch", "parallel"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash"})


def _unwrap(seg: list[str]) -> list[str]:
    """The command behind ``VAR=x sudo -E timeout 30 …``."""
    wrapped = False
    while seg:
        t = seg[0]
        if re.match(r"[A-Za-z_]\w*=", t):
            pass
        elif t in _WRAPPERS:
            wrapped = True
        elif not (wrapped and (t.startswith("-") or re.fullmatch(r"\d+[smhd]?", t))):
            return seg
        seg = seg[1:]
    return seg


def command_change(cmd: str, _depth: int = 0) -> str:
    """Why a command typed in the BOX changes the host, or "". A command that
    does not reach the host is never this module's business."""
    if not enabled() or not _MENTION.search(cmd or ""):
        return ""
    if _BYPASS.search(cmd):
        return f"{REASON} (uses the docker socket or the host helper directly)"
    parsed = _segments(cmd)
    if parsed is None or _depth > 3:
        return f"{REASON} (a docker / on-host command too complex to check)"
    for seg in parsed[0]:
        why = _segment_change(_unwrap(seg), _depth)
        if why:
            return why
    return ""


def _segment_change(seg: list[str], depth: int) -> str:
    if not seg:
        return ""
    head, args = os.path.basename(seg[0]), seg[1:]
    if head == "docker":
        return docker_change(args)
    if head == "on-host":
        return host_change(_on_host_args(args)[1])
    if head in _RUNS_ITS_ARGS:
        while args and args[0].startswith("-"):
            args = args[1:]
        inner = " ".join(args)
        # `xargs -n 1 docker rm`: start at the command, not the option's value.
        m = re.search(r"\b(?:docker|on-host)\b.*", inner, re.DOTALL)
        return command_change(m.group(0), depth + 1) if m else ""
    if head in _SHELLS:
        for a in args:
            if " " in a:
                why = command_change(a, depth + 1)
                if why:
                    return why
    return ""


# ── the script half: `docker` and `on-host` inside the box ────────────────

def _connect() -> socket.socket:
    """The helper: on this machine's loopback, or — Docker Desktop, where the
    box's loopback is a VM's — at host.docker.internal."""
    port = int(os.environ.get("AIFORGE_HOST_BRIDGE_PORT") or DEFAULT_PORT)
    last: Exception | None = None
    for host in ("127.0.0.1", "host.docker.internal"):
        try:
            s = socket.create_connection((host, port), timeout=5)
            s.settimeout(None)
            return s
        except OSError as exc:
            last = exc
    raise OSError(f"port {port}: {last}")


def _recv(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return buf


def run_on_host(cmd: str, cwd: str) -> int:
    """Run ``cmd`` through the helper, streaming its output; its exit code."""
    try:
        with open(TOKEN_FILE, encoding="utf-8") as fh:
            token = fh.read().strip()
        s = _connect()
    except OSError as exc:
        print(f"on-host: the host helper does not answer ({exc}). On the host, run: "
              "./run.sh --host-access", file=sys.stderr)
        return 125
    with s:
        s.sendall(json.dumps({"token": token, "cmd": cmd, "cwd": cwd,
                              "approved": os.environ.get(APPROVED_ENV) == "1"}).encode()
                  + b"\n")
        try:
            while True:
                kind, size = struct.unpack(">BI", _recv(s, 5))
                data = _recv(s, size)
                if kind == 0:
                    return int(data)
                out = sys.stdout.buffer if kind == 1 else sys.stderr.buffer
                out.write(data)
                out.flush()
        except EOFError:
            print("on-host: the host helper closed the connection", file=sys.stderr)
            return 125


def main(argv: list[str]) -> int:
    name, args = argv[0], argv[1:]
    cwd, cmd = _on_host_args(args)
    if name == "on-host" and not cmd.strip():
        print("usage: on-host [--cwd DIR] <command>", file=sys.stderr)
        return 2
    why = docker_change(args) if name == "docker" else host_change(cmd)
    if why and os.environ.get(APPROVED_ENV) != "1":
        print(f"{name}: refused, not approved: {why}. Only the user can approve it: run "
              f"this {name} command by itself as a chat command, not from a script, a "
              "scheduled job or an unattended run.", file=sys.stderr)
        return 126
    if name == "docker":
        os.execv(REAL_DOCKER, ["docker", *args])
    return run_on_host(cmd, cwd or os.getcwd())


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
