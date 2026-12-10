"""tmux-backed persistent bash session manager for the Doer agent.

The model calls :func:`bash` which dispatches to a per-ADK-run tmux
session. If tmux is unavailable the call degrades to a stateless
subprocess that mirrors the original ``run_shell`` behaviour so the
agent loop still works on contributor boxes lacking tmux.

Lifecycle (tmux path):

* Session ``aiforge-{run_id}`` lazily created on first call.
* Custom prompt ``__AIFORGE_PROMPT_$?__`` makes exit code parsing trivial.
* Session destroyed in :func:`destroy_session` (wired from the ADK
  finish callback).
* ``restart=True`` kills + recreates the session.

Output capped at 8 KB per call: its head and its tail (a build prints its
error last), with a marker for what was cut. A long command is checked on,
not waited out (:mod:`._tmux_job`); trailing ``&`` backgrounds the job and
returns immediately.
"""
from __future__ import annotations

import contextvars
import re
import shutil
import subprocess
import time
from typing import Any

from aiforge_core.runtime.sandbox import root

from ._trace import emit

_STDOUT_CAP_BYTES = 8000
_HEAD_BYTES = 2000            # of the cap, the start; the rest is the end
_POLL_INTERVAL_S = 0.1
#: Lines a pane keeps and a capture reads back (tmux's default is 2000).
_PANE_HISTORY = 10000


def clip(text: str, cap: int = _STDOUT_CAP_BYTES) -> tuple[str, bool]:
    """``(text cut to about cap chars, was_cut)``. A cut keeps the head AND
    the tail: a failing build prints its error last, and a head-only cut
    handed the agent pages of progress and none of the failure."""
    text = text or ""
    if len(text) <= cap:
        return text, False
    head = min(_HEAD_BYTES, cap // 4)
    tail = max(0, cap - head - 48)          # 48: room for the marker
    mark = f"\n… [{len(text) - head - tail} chars omitted] …\n"
    return text[:head] + mark + (text[-tail:] if tail else ""), True

# Per-boot random nonce in the prompt sentinel so a command whose OUTPUT happens
# to contain "__AIFORGE_PROMPT_N__" can't be mis-parsed as a shell prompt
# (wrong returncode / truncated stdout). The nonce is unpredictable, so program
# output can't accidentally forge it.
import secrets as _secrets
_NONCE = _secrets.token_hex(4)
# PS2 is empty: a multi-line command is typed as one ``{ …\n}`` group, and
# its continuation lines then echo exactly as typed.
_PROMPT_PS1 = rf"PS1='__AIFORGE_PROMPT_{_NONCE}_$?__\n' PS2=''"
_SENTINEL_RE = re.compile(rf"__AIFORGE_PROMPT_{_NONCE}_(\d+)__")

_active_sessions: dict[str, str] = {}

# The run a tool call belongs to. ADK FunctionTools don't pass ``_run_id``, so
# the runner sets this to the ADK session id before the run; bash() reads it
# when no explicit id is given. This keeps ONE persistent session per run AND
# lets ``destroy_session(session.id)`` actually match it (a per-call uuid never
# would → a leaked tmux session on every bash call). Falls back to a STABLE
# "default" so even an unset run reuses one session instead of spawning many.
_RUN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "bash_run_id", default=None)


def set_run_id(run_id: str | None) -> None:
    _RUN_ID.set(run_id)


def _effective_run_id(explicit: str | None) -> str:
    return explicit or _RUN_ID.get() or "default"


def _err_result(command: str, error: str, **extra: Any) -> dict[str, Any]:
    """Error dict with the SAME key set the success path returns, so callers
    that read ``returncode``/``stdout``/``truncated`` never KeyError."""
    base = {"ok": False, "command": command, "error": error,
            "returncode": None, "stdout": "", "stderr": "", "truncated": False}
    base.update(extra)
    return base


def _tmux_available() -> bool:
    return shutil.which("tmux") is not None


def _session_name(run_id: str) -> str:
    return f"aiforge-{run_id}"


def _session_exists(name: str) -> bool:
    proc = subprocess.run(
        ["tmux", "has-session", "-t", name],
        capture_output=True,
    )
    return proc.returncode == 0


def _capture(name: str) -> str:
    proc = subprocess.run(
        ["tmux", "capture-pane", "-p", "-t", name, "-S", f"-{_PANE_HISTORY}"],
        capture_output=True,
    )
    return proc.stdout.decode("utf-8", "replace")


def send_text(name: str, text: str) -> None:
    """Type ``text`` into pane ``name`` literally, then press Enter.

    ``-l``: a command that is also a key name ("Enter", "C-c") is typed, not
    pressed. tmux still reads an argument ENDING in ``;`` as its own command
    separator (``echo a;`` lost the ``;``, ``find … \\;`` the backslash) and
    keeps that last ``;`` only when escaped — so it is escaped."""
    if text.endswith(";"):
        text = text[:-1] + "\\;"
    subprocess.run(["tmux", "send-keys", "-l", "-t", name, "--", text],
                   check=True, capture_output=True)
    subprocess.run(["tmux", "send-keys", "-t", name, "Enter"],
                   check=True, capture_output=True)


def typed_form(command: str) -> str:
    """What is typed for ``command``. Each line of a multi-line command got
    its own prompt, and the run was read as over only at the first — so the
    pane looked busy forever. It is typed as one ``{ …\\n}`` group instead:
    one prompt, after all of it, with the last command's exit code (as
    running the lines in turn gives)."""
    cmd = command.rstrip("\r\n")
    if "\n" not in cmd:
        return cmd
    if _REPL_FIRST_LINE.match(cmd.split("\n", 1)[0]):
        # The later lines are input for the program the first line starts
        # (python3, psql, node …), not bash: grouped they would be parsed
        # as bash and fail. Typed line by line, as they always were.
        return cmd
    return "{ " + cmd + "\n}"


#: A first line that only starts an interactive program (no script / -c /
#: -e argument), so the lines after it are that program's input.
_REPL_FIRST_LINE = re.compile(
    r"^\s*(?:sudo\s+)?(?:python[\d.]*|ipython|node|irb|psql|mysql|sqlite3|"
    r"redis-cli|mongo(?:sh)?|ghci|lua|R|julia|bc|ftp|sftp)"
    r"(?:\s+(?!-[ce]\b)[^\s|;&<>]+)*\s*$")


def _deepen_history(name: str) -> None:
    """Give the pane ``_PANE_HISTORY`` lines of scrollback. A pane's history
    size is fixed when the pane is made, so the session's one window is
    replaced by one made after the option is set. Best-effort: the default
    history still works, it only holds less."""
    try:
        win = subprocess.run(
            ["tmux", "display-message", "-p", "-t", name, "#{window_id}"],
            capture_output=True)
        wid = (win.stdout or b"").decode("utf-8", "replace").strip()
        if not wid.startswith("@"):
            return
        subprocess.run(["tmux", "set-option", "-t", name, "history-limit",
                        str(_PANE_HISTORY)], capture_output=True)
        subprocess.run(["tmux", "new-window", "-k", "-t", wid, "-c",
                        str(root()), "bash", "--noprofile", "--norc"],
                       capture_output=True)
    except Exception:  # noqa: BLE001
        pass


def _create_session(run_id: str) -> str:
    name = _session_name(run_id)
    if _session_exists(name):
        return name
    subprocess.run(
        [
            "tmux", "new-session", "-d", "-s", name,
            "-c", str(root()), "bash", "--noprofile", "--norc",
        ],
        check=True, capture_output=True,
    )
    _deepen_history(name)
    send_text(name, _PROMPT_PS1)
    send_text(name, "clear")
    # Give the shell time to print the first prompt sentinel.
    time.sleep(0.3)
    _drain_until_prompt(name, timeout=5, expect_initial_only=True)
    _active_sessions[run_id] = name
    emit("BashSession", {"session": name, "action": "created"})
    return name


def _drain_until_prompt(
    name: str, timeout: int, expect_initial_only: bool = False,
) -> tuple[str, int | None, bool]:
    """Poll capture-pane until the sentinel reappears or timeout hits.

    Returns ``(stdout_text, returncode|None, timed_out)``. When
    ``expect_initial_only`` is True we only need to see ONE sentinel
    (used right after session create to acknowledge the first prompt).
    """
    deadline = time.monotonic() + timeout
    last_seen = ""
    try:
        from aiforge_core.runtime import chat_cancel as _cc
        from aiforge_core.runtime.run_interrupt import attention as _why
        _sid = _cc.active()
    except Exception:  # noqa: BLE001
        _cc, _sid, _why = None, None, (lambda _s, **_k: None)
    while time.monotonic() < deadline:
        # Stop kills the pane. A message stops it only when the message
        # asks to stop or replace the command.
        _hit = _why(_sid, only_replace=True)
        if _hit in ("stop", "steer") or (
                _cc is not None and _sid is not None and _cc.is_cancelled(_sid)):
            try:
                subprocess.run(["tmux", "send-keys", "-t", name, "C-c"],
                               capture_output=True)
            except Exception:  # noqa: BLE001
                pass
            # -130 stop, -131 a new message: the caller must not treat that
            # as a normal command failure.
            return last_seen, (-131 if _hit == "steer" else -130), False
        pane = _capture(name)
        matches = list(_SENTINEL_RE.finditer(pane))
        if expect_initial_only and len(matches) >= 1:
            return "", int(matches[-1].group(1)), False
        if len(matches) >= 2:
            second_last = matches[-2]
            last = matches[-1]
            body = pane[second_last.end() : last.start()]
            rc = int(last.group(1))
            return body.strip("\n"), rc, False
        last_seen = pane
        time.sleep(_POLL_INTERVAL_S)
    return last_seen, None, True


def _strip_echoed_command(body: str, command: str) -> str:
    r"""Drop the pane's echo of the command we just typed.

    ``tmux send-keys`` types into a pty, so the shell echoes the command back
    into the pane before its output. Everything between two prompt sentinels
    therefore starts with the command itself, and every tmux-path bash() used
    to hand the agent ``"echo $FOO\nbar"`` where the stateless path returns
    ``"bar"``. The echo can be WRAPPED across pane-width lines, so lines are
    consumed (whitespace-insensitively) until they account for the command —
    and if they never do, the body is returned untouched rather than guessing.
    """
    if not body or not command.strip():
        return body
    target = "".join(command.split())
    lines = body.split("\n")
    acc = ""
    for i, line in enumerate(lines):
        acc += "".join(line.split())
        if not target.startswith(acc):
            return body            # not an echo — keep every byte
        if acc == target:
            return "\n".join(lines[i + 1:]).strip("\n")
    return body                    # ran out of lines mid-echo: keep as-is


def _completed_result(command: str, returncode, out_b, err_b) -> dict[str, Any]:
    out_s, out_cut = clip((out_b or b"").decode("utf-8", "replace"))
    err_s, err_cut = clip((err_b or b"").decode("utf-8", "replace"))
    return {"ok": returncode == 0, "command": command, "returncode": returncode,
            "stdout": out_s, "stderr": err_s, "truncated": out_cut or err_cut}


def _run_cancellable(command: str, timeout: int, *_legacy) -> dict[str, Any]:
    """``command`` under a wall clock of ``timeout`` s in its own process group,
    so Stop kills the whole tree (the chat session is read by
    :func:`_run_checked`). Output goes to spool files, not pipes: a pipe
    nobody read filled at 64 KB and the build blocked until killed, and a
    grandchild holding the pipe kept the drain waiting after a timeout."""
    return _run_checked(command, float(timeout), handoff=False)


def _run_plain(command: str, timeout: int) -> dict[str, Any]:
    """Outside a chat run: the same spooled, group-killed run."""
    return _run_checked(command, float(timeout), handoff=False)


def _run_checked(command: str, wall_s: float, *, argv=None,
                 spawned=None, handoff: bool = True) -> dict[str, Any]:
    """No wall clock unless one was asked for: checked on like run_shell —
    still running at the check-in (or printing an error / a prompt) it comes
    back as a job for command_wait / command_output / command_kill; killed
    only when it looks hung (no output, no CPU for AIFORGE_CMD_IDLE_S).
    ``argv`` runs instead of ``command`` itself (the docker sandbox's
    ``docker exec``); ``spawned(pgid)`` is told the new process group first.
    ``handoff=False`` waits it out instead (an explicit ``timeout``)."""
    from aiforge_core.runtime import chat_cancel, cmd_jobs
    from aiforge_core.runtime.cmd_idle import idle_limit_s
    from aiforge_core.runtime.doer_tools._shell_run import run_to_completion
    from aiforge_core.runtime.run_interrupt import attention as _why
    from aiforge_core.runtime.run_interrupt import steered as _steered
    sid = chat_cancel.active()

    def _hit():
        if sid is None:
            return None
        got = _why(sid, only_replace=True)
        if got == "steer":
            return "steer"
        return "stop" if got == "stop" or chat_cancel.is_cancelled(sid) else None

    def _track(pgid):
        if spawned is not None:
            spawned(pgid)
        if sid is not None:
            chat_cancel.track_pgid(sid, pgid)
    res = run_to_completion(argv or command, root(), wall_s, idle_limit_s(),
                            checkin_s=(cmd_jobs.checkin_s(command)
                                       if handoff else 0.0), cmd=command,
                            on_spawn=_track, interrupt=_hit)
    if "job" in res:
        return {**res["job"], "command": command}
    why = res.get("why")
    if why == "steer":
        return _steered(command=command)
    if why == "stop":
        return _err_result(command, "stopped by user", stopped=True)
    if why:
        msg = {"timeout": "timeout",
               "hung": "hung: no output and no CPU activity — the command "
                       "looks HUNG"}.get(why, why)
        return _err_result(command, msg, truncated=True,
                           stdout=clip(res.get("out") or "")[0])
    return _completed_result(command, res.get("code"),
                             (res.get("out") or "").encode(),
                             (res.get("err") or "").encode())


def _fallback_run(command: str, timeout: int) -> dict[str, Any]:
    if not timeout or timeout <= 0:
        from aiforge_core.runtime.cmd_idle import wall_cap_s
        return _run_checked(command, wall_cap_s(None, "AIFORGE_SHELL_TIMEOUT"))
    from aiforge_core.runtime import chat_cancel
    from aiforge_core.runtime.run_interrupt import attention as _why
    from aiforge_core.runtime.run_interrupt import steered as _steered
    sid = chat_cancel.active()
    if sid is None:
        try:
            return _run_plain(command, timeout)
        except Exception as exc:  # noqa: BLE001
            return _err_result(command, str(exc))
    if _why(sid, only_replace=True) == "steer":
        return _steered(command=command)
    if chat_cancel.is_cancelled(sid):
        return _err_result(command, "stopped by user", stopped=True)
    try:
        return _run_cancellable(command, timeout)
    except Exception as exc:  # noqa: BLE001
        return _err_result(command, str(exc))


def bash(
    command: str,
    *,
    restart: bool = False,
    timeout: int = 0,
    _run_id: str | None = None,
) -> dict[str, Any]:
    """Run ``command`` in the persistent session for ``_run_id``.

    Falls back to stateless subprocess when tmux is unavailable. Soft-
    error contract: failures return ``{ok: False, error, ...}``.

    No time limit by default in the tmux session: a command still running
    after AIFORGE_CMD_CHECKIN_S (or printing an error / a prompt first) comes
    back as a running job (``id``, output so far) for command_wait /
    command_output / command_kill; the pane stays busy until it ends.
    ``timeout`` (or AIFORGE_SHELL_TIMEOUT) is an explicit wall clock. The
    sandbox and tmux-less paths have none by default either and are checked
    on the same way (the sandbox one measures and stops the command inside
    its container).
    """
    if not command or not command.strip():
        return _err_result(command or "", "empty_command")
    # Delete policy: autonomous for everything else, ask before deleting.
    from aiforge_core.runtime.tools import delete_guard
    if delete_guard.removes_vcs_history(command):
        # No human here to see it: the repository's history is never deleted.
        return _err_result(command, delete_guard.vcs_history_refusal(command),
                           blocked="vcs_history")
    if not delete_guard.allow_delete() \
            and delete_guard.is_destructive_delete(command):
        return _err_result(command, delete_guard.REFUSAL, blocked="delete")
    # Optional Docker sandbox (sub #7) takes precedence when opted in.
    from aiforge_core.runtime import docker_sandbox
    if docker_sandbox.is_enabled():
        return docker_sandbox.exec_in_container(
            _effective_run_id(_run_id), command, timeout=timeout or 0)

    if not _tmux_available():
        emit("BashFallback", {"reason": "tmux_missing"})
        return _fallback_run(command, timeout or 0)

    _run_id = _effective_run_id(_run_id)

    name = _session_name(_run_id)
    if restart and _session_exists(name):
        destroy_session(_run_id)
    from . import _tmux_job
    held = _tmux_job.busy(name)
    if held is not None:
        # Never type into a running program: the pane is the session.
        return _err_result(
            command, f"the shell is still running `{held.cmd[:120]}` (id "
            f"{held.key}): command_wait / command_output / command_kill it "
            "first, or pass restart=True for a fresh shell", busy=held.key)
    _create_session(_run_id)

    if command.rstrip().endswith("&"):
        send_text(name, typed_form(command))
        return {
            "ok": True, "command": command, "backgrounded": True,
            "returncode": 0, "stdout": "", "truncated": False,
        }

    # Checked on, not waited out: still running at the check-in, or printing
    # an error / a prompt, the command comes back as a job for command_wait /
    # command_output / command_kill (as run_shell's do).
    from aiforge_core.runtime.cmd_idle import wall_cap_s
    return _tmux_job.run(name, command, _run_id,
                         wall_cap_s(timeout or None, "AIFORGE_SHELL_TIMEOUT"))


def destroy_session(run_id: str) -> None:
    """Kill the tmux session associated with ``run_id`` (best-effort)."""
    name = _active_sessions.pop(run_id, _session_name(run_id))
    if not _tmux_available():
        return
    if _session_exists(name):
        subprocess.run(
            ["tmux", "kill-session", "-t", name],
            capture_output=True,
        )
        emit("BashSession", {"session": name, "action": "destroyed"})
