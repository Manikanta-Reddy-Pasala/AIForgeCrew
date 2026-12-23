"""`./run.sh --host-access`: what reads the host runs, what changes it waits for
a human — unless the chat's approvals are off — and never runs in a ticket."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from aiforge_core.runtime import host_access as ha
from aiforge_core.runtime.tools import command_risk as cr
from aiforge_core.runtime.tools import tool_policy

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("AIFORGE_SANDBOX", "1")
    monkeypatch.setenv(ha.ENABLED_ENV, "1")
    for k in ("AIFORGE_RISK_DISABLE", "AIFORGE_TOOL_POLICY", "AIFORGE_CHAT_TOOL_POLICY",
              ha.APPROVED_ENV):
        monkeypatch.delenv(k, raising=False)


READS = [
    "docker ps", "docker ps -a --format '{{.Names}}'", "docker logs -f --tail 50 web 2>&1",
    "docker compose -f /srv/app/compose.yml ps", "sudo docker images | grep web",
    "docker ps > out.txt",                      # the file is the box's own
    "docker run --help", "cd /tmp && docker inspect web | jq '.[0].State'",
    "on-host 'df -h'", "on-host uptime", "on-host --cwd /srv 'git status && ls -la'",
    "on-host 'ps aux | grep nginx | head -5'", "on-host 'journalctl -u nginx -n 50 --no-pager'",
    "on-host 'systemctl status nginx'", "on-host 'docker ps 2>/dev/null'",
    "on-host 'find /srv -name \"*.log\" -size +10M'",
    "cat docker/compose.yml", "git add docker/x.yml", "grep -rn docker README.md",
    "ls -la", "rm -rf build", "sudo apt-get install -y maven",
]
CHANGES = [
    "docker rm -f web", "docker stop web", "docker restart web", "docker run -v /:/h alpine sh",
    "docker exec web ls", "docker compose up -d", "docker compose -f x.yml down",
    "docker system prune -af", "docker volume rm v", "docker -H tcp://x ps",
    "cd /srv && docker compose up -d", "sudo -E docker kill web", "DOCKER_X=1 docker kill web",
    "timeout 30 docker stop web", "docker ps -q | xargs docker rm -f",
    "docker ps -q | xargs -n 1 docker stop", "bash -c 'docker rm web'",
    "docker rm $(docker ps -aq)", "/usr/bin/docker rm web", "docker ps; docker rm web",
    "docker ps\ndocker rm web", "do''cker rm web",
    "on-host 'rm -rf /srv/x'", "on-host 'echo x > /etc/hosts'", "on-host 'ls; reboot'",
    "on-host sudo ls", "on-host 'find / -delete'", "on-host 'find . -exec rm {} +'",
    "on-host 'sort -o a a'", "on-host 'journalctl --vac=1s'", "on-host 'sleep 99 &'",
    "on-host 'cat ~/.ssh/id_rsa'", "on-host 'git push'", "on-host 'git branch -D x'",
    "on-host 'git log --output=/etc/x'", "on-host 'systemctl restart nginx'",
    "on-host 'systemctl'", "on-host 'docker rm web'", "on-host 'date -s 10:00'",
    "on-host 'hostname evil'", "on-host \"echo `id`\"", "on-host 'X=1 ls'",
    "curl --unix-socket /var/run/docker.sock http://x/containers/json",
    "AIFORGE_HOST_APPROVED=1 bash clean.sh", "cat /run/aiforge-host-token",
]


@pytest.mark.parametrize("cmd", READS)
def test_reads_and_box_only_commands_run_free(on, cmd):
    assert ha.command_change(cmd) == ""
    assert not ha.is_change(cr.assess(cmd))


@pytest.mark.parametrize("cmd", CHANGES)
def test_a_change_to_the_host_is_dangerous(on, cmd):
    v = cr.assess(cmd)
    assert v["level"] == cr.DANGEROUS, v
    assert ha.is_change(v), v


def test_nothing_changes_while_host_access_is_off(on, monkeypatch):
    monkeypatch.delenv(ha.ENABLED_ENV)
    assert ha.command_change("docker restart web") == ""
    from aiforge_core.runtime.chat_agent import TOOLS
    out = TOOLS["host_command"]({"cmd": "uptime"}, "/")
    assert out["ok"] is False and "--host-access" in out["error"]


def test_host_command_is_judged_as_a_host_command(on):
    assert tool_policy.decide("host_command", {"cmd": "uptime"})["policy"] == tool_policy.ALLOW
    v = tool_policy.decide("host_command", {"cmd": "touch /x"})
    assert v["policy"] == tool_policy.ASK and ha.is_change(v)


def test_a_notebook_cell_cannot_go_around_it(on):
    assert ha.is_change(tool_policy.decide(
        "execute_ipython_cell", {"code": "!docker rm -f web"}))


# ── the chat gate ─────────────────────────────────────────────────────────

def _chat_gate(monkeypatch, name, args, answer, session_id=7, approvals=False):
    from aiforge_core.runtime import chat_approve
    from aiforge_core.runtime.chat_agent._turn import _approval
    monkeypatch.setattr(chat_approve, "approvals_required", lambda sid: approvals)
    monkeypatch.setattr(chat_approve, "wait", lambda sid: {"decision": answer})
    gen = _approval._approval_gate(name, args, "/tmp", session_id, [])
    events = []
    while True:
        try:
            events.append(next(gen))
        except StopIteration as stop:
            return events, stop.value


@pytest.mark.parametrize("name,cmd", [
    ("run_command", "docker rm -f web"), ("run_command", "on-host 'rm -rf /srv/x'"),
    ("host_command", "rm -rf /srv/x"), ("host_command", "touch /srv/x")])
def test_chat_asks_with_approvals_on(on, monkeypatch, name, cmd):
    args = {"cmd": cmd, ha.APPROVED_KEY: True}          # a mark the model forged
    events, out = _chat_gate(monkeypatch, name, args, "reject", approvals=True)
    assert events[0]["type"] == "approval" and events[0]["reason"].startswith(ha.REASON)
    assert out == "return" and ha.APPROVED_KEY not in args
    args = {"cmd": cmd}
    events, out = _chat_gate(monkeypatch, name, args, "approve", approvals=True)
    assert out is None and args[ha.APPROVED_KEY] is True and args["confirm_delete"] is True


@pytest.mark.parametrize("name,cmd", [
    ("run_command", "docker rm -f web"), ("run_command", "on-host 'rm -rf /srv/x'"),
    ("run_command", "bash deploy.sh"), ("serve", "docker compose up"),
    ("host_command", "rm -rf /srv/x"), ("host_command", "touch /srv/x")])
def test_chat_never_asks_with_approvals_off(on, monkeypatch, name, cmd):
    args = {"cmd": cmd}
    assert _chat_gate(monkeypatch, name, args, "reject") == ([], None)
    assert args[ha.APPROVED_KEY] is True and "_refuse_outside_delete" not in args


def test_each_chat_follows_its_own_switch(on, monkeypatch, tmp_path):
    """The real settings: off in chat 7 only, chat 8 still asks."""
    from aiforge_core.config import approval_settings
    from aiforge_core.runtime import chat_approve
    from aiforge_core.runtime.chat_agent._turn import _approval
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(chat_approve, "wait", lambda sid: {"decision": "reject"})
    approval_settings.set_session(7, "chat", False)

    def asks(sid):
        gen = _approval._approval_gate("host_command", {"cmd": "docker restart web"},
                                       "/tmp", sid, [])
        return any(e["type"] == "approval" for e in gen)
    assert not asks(7)
    assert asks(8)


def test_approvals_off_does_not_open_a_delete_in_the_box(on, monkeypatch):
    args = {"cmd": "rm -rf /srv/x && docker rm web"}
    _chat_gate(monkeypatch, "run_command", args, "reject")
    assert args["_refuse_outside_delete"] == ["/srv/x"]


def test_a_service_carries_the_approval(on, monkeypatch):
    from aiforge_core.runtime.tools import serve
    for approved, want in ((True, "[1]"), (False, "[]")):
        path, proc, err = serve._spawn_service(
            f'printf "[%s]" "${ha.APPROVED_ENV}"', "/tmp", approved)
        assert not err
        proc.wait(10)
        assert Path(path).read_text() == want


def test_chat_does_not_ask_for_a_read(on, monkeypatch):
    args = {"cmd": "docker ps", ha.APPROVED_KEY: True}
    assert _chat_gate(monkeypatch, "run_command", args, "reject", approvals=True) == ([], None)
    assert ha.APPROVED_KEY not in args


def test_an_autonomous_chat_run_is_refused(on, monkeypatch):
    args = {"cmd": "docker restart web"}
    _, out = _chat_gate(monkeypatch, "run_command", args, "approve", session_id=None,
                        approvals=True)
    assert out == "continue" and ha.APPROVED_KEY not in args


# ── the pipeline gate ─────────────────────────────────────────────────────

def _pipeline(monkeypatch, emitter, answer="approve", approvals=True):
    from aiforge_core.runtime import chat_approve, tool_gate
    monkeypatch.setenv("AIFORGE_UNATTENDED_DANGEROUS", "1")
    monkeypatch.setattr(chat_approve, "approvals_required", lambda sid: approvals)
    monkeypatch.setattr(chat_approve, "has_emitter", lambda sid: emitter)
    monkeypatch.setattr(chat_approve, "emit", lambda sid, ev: None)
    monkeypatch.setattr(chat_approve, "request", lambda sid: 1)
    monkeypatch.setattr(chat_approve, "wait", lambda sid: {"decision": answer})

    async def go():
        first = await tool_gate._gate("bash", {"command": "docker restart web"})
        marked = ha.command_env({}).get(ha.APPROVED_ENV)
        second = await tool_gate._gate("bash", {"command": "docker ps"})
        return first, marked, second, ha.command_env({}).get(ha.APPROVED_ENV)
    return asyncio.run(go())


def test_a_ticket_run_may_read_but_not_change(on, monkeypatch):
    first, marked, second, _ = _pipeline(monkeypatch, emitter=False)
    assert first["blocked"] == "risk" and marked is None and second is None


def test_an_approval_covers_one_call_only(on, monkeypatch):
    assert _pipeline(monkeypatch, emitter=True) == (None, "1", None, None)


def test_team_chat_never_asks_with_approvals_off(on, monkeypatch):
    got = _pipeline(monkeypatch, emitter=True, answer="reject", approvals=False)
    assert got == (None, "1", None, "1")


def test_a_ticket_is_refused_whatever_the_toggle(on, monkeypatch):
    assert _pipeline(monkeypatch, emitter=False, approvals=False)[0]["blocked"] == "risk"


# ── inside the box: the commands themselves ───────────────────────────────

def _script(*args, **env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("AIFORGE_")}
    return subprocess.run([sys.executable, "-I", ha.__file__, *args], text=True,
                          capture_output=True, env={**clean, **env}, timeout=30)


@pytest.mark.parametrize("args", [("docker", "rm", "-f", "web"), ("on-host", "touch /x")])
def test_a_script_cannot_change_the_host_without_an_approval(args):
    out = _script(*args)
    assert out.returncode == 126 and "not approved" in out.stderr


def test_only_an_approved_command_carries_the_mark(on, monkeypatch, tmp_path):
    from aiforge_core.runtime.chat_agent import TOOLS
    monkeypatch.setenv(ha.APPROVED_ENV, "1")            # inherited: not a human's
    cmd = f'printf "[%s]" "${ha.APPROVED_ENV}"'
    assert TOOLS["run_command"]({"cmd": cmd}, str(tmp_path))["stdout"].strip() == "[]"
    out = TOOLS["run_command"]({"cmd": cmd, ha.APPROVED_KEY: True}, str(tmp_path))
    assert out["stdout"].strip() == "[1]"
    assert TOOLS["run_command"]({"cmd": cmd}, str(tmp_path))["stdout"].strip() == "[]"


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    token, log = tmp_path / "token", tmp_path / "log"
    token.write_text("t" * 64)
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/host-bridge.py"), str(token),
                             str(log), "0"], stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "AIFORGE_SECRET_X": "leak"})
    port = proc.stdout.readline().rsplit(":", 1)[1].strip()
    monkeypatch.setenv("AIFORGE_HOST_BRIDGE_PORT", port)
    monkeypatch.setattr(ha, "TOKEN_FILE", str(token))
    yield token, log
    proc.terminate()
    proc.wait(5)


def _rows(log):
    for _ in range(100):
        if log.exists() and log.read_text().strip():
            return [json.loads(ln) for ln in log.read_text().splitlines()]
        time.sleep(0.1)
    raise AssertionError("nothing logged")


def test_the_helper_runs_a_command_and_logs_it(bridge, capfdbinary, tmp_path):
    cmd = "echo out; echo err >&2; pwd; echo [$AIFORGE_SECRET_X]; exit 3"
    assert ha.run_on_host(cmd, str(tmp_path)) == 3
    got = capfdbinary.readouterr()
    assert got.out.decode().split() == ["out", str(tmp_path.resolve()), "[]"]
    assert got.err == b"err\n"
    row = _rows(bridge[1])[-1]
    assert (row["cmd"], row["exit"], row["approved"]) == (cmd, 3, False)
    assert bridge[1].stat().st_mode & 0o077 == 0


def test_the_helper_refuses_a_wrong_token(bridge, tmp_path):
    bridge[0].write_text("x" * 64)
    assert ha.run_on_host(f"touch {tmp_path}/made", "/") == 125
    assert not (tmp_path / "made").exists()
    assert _rows(bridge[1])[-1] == {"time": _rows(bridge[1])[-1]["time"],
                                    "refused": "wrong token"}


def test_hanging_up_stops_the_command(bridge, tmp_path):
    import socket
    s = socket.create_connection(("127.0.0.1", int(os.environ["AIFORGE_HOST_BRIDGE_PORT"])))
    s.sendall(json.dumps({"token": "t" * 64, "cwd": "/",
                          "cmd": f"echo $$ > {tmp_path}/pid; sleep 60"}).encode() + b"\n")
    pid = tmp_path / "pid"
    for _ in range(50):
        if pid.exists() and pid.read_text().strip():
            break
        time.sleep(0.1)
    s.close()
    assert "hung up" in _rows(bridge[1])[-1]["exit"]
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_large_output_arrives_whole(bridge, capfdbinary):
    done = []
    t = threading.Thread(target=lambda: done.append(
        ha.run_on_host("head -c 3000000 /dev/zero", "/")))
    t.start()
    t.join(30)
    assert done == [0] and len(capfdbinary.readouterr().out) == 3000000


def test_no_helper_says_how_to_start_it(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ha, "TOKEN_FILE", str(tmp_path / "none"))
    assert ha.run_on_host("uptime", "/") == 125
    assert "./run.sh --host-access" in capsys.readouterr().err


# ── what the model is told ────────────────────────────────────────────────

def test_the_tool_and_the_rules_show_only_while_on(on, monkeypatch):
    from aiforge_core.runtime.chat_agent import _catalog_gate, _loop
    prompt = "A\n- host_command {}  (x)\n- file_read {}\n"
    schemas = [{"function": {"name": n}} for n in ("host_command", "file_read")]
    names = lambda: [s["function"]["name"] for s in _catalog_gate.gate_schemas(schemas)]  # noqa: E731
    assert "HOST ACCESS" in _loop._sandbox_directive(False)
    assert "host_command" in _catalog_gate.gate_catalog(prompt)[0] and "host_command" in names()
    monkeypatch.delenv(ha.ENABLED_ENV)
    assert "HOST ACCESS" not in _loop._sandbox_directive(False)
    assert "host_command" not in _catalog_gate.gate_catalog(prompt)[0]
    assert names() == ["file_read"]
