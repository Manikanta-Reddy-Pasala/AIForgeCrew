"""SMTP/IMAP from the docker sandbox: through the CONNECT exit, not directly
(a direct connection there fails with "Name or service not known")."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import threading
from pathlib import Path

import pytest

from aiforge_core.net import mail_exit
from aiforge_core.runtime.tools import email_tool as et

REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("typed,want", [
    ("smtp.corp.com", ("smtp.corp.com", None)),
    (" smtp.corp.com:465 ", ("smtp.corp.com", 465)),
    ("https://smtp.corp.com/", ("smtp.corp.com", None)),
    ("smtps://smtp.corp.com:465", ("smtp.corp.com", 465)),
    ("smtp.corp.com/", ("smtp.corp.com", None)),
    ("::1", ("::1", None)),
    ("[::1]:25", ("::1", 25)),
    ("me@corp.com", ("me@corp.com", None)),
    ("", ("", None)),
])
def test_split_host(typed, want):
    assert mail_exit.split_host(typed) == want


@pytest.fixture
def exit_mod(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "ssh_egress_mail", REPO / "docker" / "isolated" / "ssh-egress.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "POLICY", str(tmp_path))
    for v in ("AIFORGE_SSH_EGRESS", "AIFORGE_SSH_PORTS", "AIFORGE_MAIL_PORTS"):
        monkeypatch.delenv(v, raising=False)
    return mod


@pytest.fixture
def box(monkeypatch, exit_mod):
    """An isolated box: names do not resolve in it, only the exit gets out."""
    loop = asyncio.new_event_loop()
    srv = loop.run_until_complete(asyncio.start_server(exit_mod.handle, "127.0.0.1", 0))
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    monkeypatch.setenv("AIFORGE_SSH_PROXY",
                       f"127.0.0.1:{srv.sockets[0].getsockname()[1]}")
    monkeypatch.delenv("AIFORGE_SSH_DIRECT_PRIVATE", raising=False)
    monkeypatch.setattr(exit_mod, "resolve", lambda h, p: ("127.0.0.1", None))
    real = socket.getaddrinfo

    def no_dns(host, *a, **kw):
        if host == "127.0.0.1":
            return real(host, *a, **kw)
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    yield exit_mod
    loop.call_soon_threadsafe(loop.stop)
    t.join(5)


def _server(greeting: bytes, answer):
    ls = socket.create_server(("127.0.0.1", 0))

    def run():
        while True:
            try:
                c, _ = ls.accept()
            except OSError:
                return
            with c, c.makefile("rb") as f:
                c.sendall(greeting)
                for line in f:
                    c.sendall(answer(line))
    threading.Thread(target=run, daemon=True).start()
    return ls


def _allow(tmp_path, *hosts):
    (tmp_path / "hosts.json").write_text(json.dumps({"hosts": list(hosts)}))


def test_smtp_and_imap_reach_an_allowlisted_host(box, monkeypatch, tmp_path):
    smtp = _server(b"220 hi\r\n", lambda _l: b"250 ok\r\n")

    def imap_answer(line):
        tag, cmd = line.split()[:2]
        extra = b"* CAPABILITY IMAP4rev1\r\n" if cmd == b"CAPABILITY" else b""
        return extra + tag + b" OK done\r\n"
    imap = _server(b"* OK hi\r\n", imap_answer)
    sp, ip = smtp.getsockname()[1], imap.getsockname()[1]
    monkeypatch.setenv("AIFORGE_MAIL_PORTS", f"{sp},{ip}")
    _allow(tmp_path, "corp.example")
    s = mail_exit.smtp("smtp.corp.example", sp, timeout=5)
    assert s.ehlo()[0] == 250
    s.close()
    m = mail_exit.imap("imap.corp.example", ip, timeout=5)
    assert m.noop()[0] == "OK"
    m.shutdown()
    smtp.close()
    imap.close()


def test_a_host_not_on_the_allowlist_says_what_to_do(box):
    with pytest.raises(OSError, match="Settings → Egress allowlist"):
        mail_exit.smtp("smtp.other.example", 587, timeout=5)


def test_the_lan_stays_direct_in_guarded_mode(monkeypatch):
    monkeypatch.setenv("AIFORGE_SSH_PROXY", "127.0.0.1:18889")
    monkeypatch.setenv("AIFORGE_SSH_DIRECT_PRIVATE", "1")
    ip = {"mail.lan": "10.0.0.9", "smtp.pub.example": "93.184.216.34"}
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda h, p, **kw: [(2, 1, 6, "", (ip[h], p))])
    assert mail_exit.exit_for("mail.lan", 587) is None
    assert mail_exit.exit_for("smtp.pub.example", 587) == ("127.0.0.1", 18889)
    monkeypatch.delenv("AIFORGE_SSH_PROXY")
    assert mail_exit.exit_for("smtp.pub.example", 587) is None


def test_a_name_that_does_not_resolve_is_named(monkeypatch):
    monkeypatch.delenv("AIFORGE_SSH_PROXY", raising=False)

    def boom(*a, **kw):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    with pytest.raises(OSError, match="'smtp.typo.example' does not resolve"):
        mail_exit.smtp("smtp.typo.example", 587, timeout=5)
    with pytest.raises(OSError, match="that is an email address"):
        mail_exit.imap("me@corp.example", 993, timeout=5)


def test_a_pasted_url_is_read_as_its_host(monkeypatch):
    monkeypatch.setenv("AIFORGE_SMTP_HOST", "smtps://smtp.corp.example:465")
    monkeypatch.delenv("AIFORGE_SMTP_PORT", raising=False)
    monkeypatch.setattr(et, "_stored", dict)
    c = et._smtp_conf()
    assert (c["host"], c["port"]) == ("smtp.corp.example", 465)


def test_the_exit_opens_mail_only_to_allowlisted_hosts(exit_mod, monkeypatch, tmp_path):
    _allow(tmp_path, "corp.example")
    for m in ("any", "off", "allowlist"):            # the SSH switch is not mail's
        monkeypatch.setenv("AIFORGE_SSH_EGRESS", m)
        assert exit_mod.allowed("smtp.corp.example", 587) is None
        assert "not on the network allowlist" in exit_mod.allowed("evil.example", 587)
    assert exit_mod.allowed("smtp.corp.example", 25) is None
    assert "not on the network allowlist" in exit_mod.allowed("evil.example", 25)
    assert "mail ports" in exit_mod.allowed("smtp.corp.example", 2525)
    monkeypatch.setenv("AIFORGE_MAIL_PORTS", "off")
    assert exit_mod.allowed("smtp.corp.example", 587)
