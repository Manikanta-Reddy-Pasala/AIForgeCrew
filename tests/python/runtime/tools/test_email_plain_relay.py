"""SMTP without encryption: an internal relay on port 25, no login."""
from __future__ import annotations

import socket
import threading

import pytest

from aiforge_core.runtime.tools import email_tool as et


@pytest.fixture
def relay(monkeypatch):
    """A real relay offering neither STARTTLS nor AUTH; records what it reads."""
    ls = socket.create_server(("127.0.0.1", 0))
    seen: list[bytes] = []

    def run():
        while True:
            try:
                c, _ = ls.accept()
            except OSError:
                return
            with c, c.makefile("rb") as f:
                c.sendall(b"220 relay\r\n")
                data = False
                for line in f:
                    seen.append(line)
                    if data:
                        if line == b".\r\n":
                            data = False
                            c.sendall(b"250 queued\r\n")
                        continue
                    data = line.upper().startswith(b"DATA")
                    c.sendall(b"354 go\r\n" if data else b"250 ok\r\n")
    threading.Thread(target=run, daemon=True).start()
    for v in ("USER", "PASSWORD", "STARTTLS", "PLAIN"):
        monkeypatch.delenv(f"AIFORGE_SMTP_{v}", raising=False)
    monkeypatch.delenv("AIFORGE_IMAP_HOST", raising=False)
    monkeypatch.delenv("AIFORGE_SSH_PROXY", raising=False)
    monkeypatch.setattr(et, "_stored", dict)
    monkeypatch.setattr("aiforge_core.net.egress.allow", lambda *a, **k: None)
    monkeypatch.setenv("AIFORGE_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("AIFORGE_SMTP_PORT", str(ls.getsockname()[1]))
    monkeypatch.setenv("AIFORGE_SMTP_FROM", "bot@corp.example")
    yield seen
    ls.close()


def test_a_plain_relay_tests_and_sends(relay, monkeypatch):
    monkeypatch.setenv("AIFORGE_SMTP_PLAIN", "1")
    assert et.email_test()["ok"] is True
    out = et.email_send({"to": "a@corp.example", "subject": "s", "body": "hello"})
    assert out["ok"] is True, out
    assert b"hello\r\n" in relay


def test_a_password_is_never_sent_unencrypted(relay, monkeypatch):
    monkeypatch.setenv("AIFORGE_SMTP_PLAIN", "1")
    monkeypatch.setenv("AIFORGE_SMTP_USER", "bot")
    monkeypatch.setenv("AIFORGE_SMTP_PASSWORD", "s3cr3t")
    out = et.email_test()
    assert out["ok"] is False and "clear the SMTP username" in out["error"]
    assert relay == []


def test_encryption_is_not_dropped_unless_asked(relay):
    """No STARTTLS on the server: an error naming the option, no fallback."""
    out = et.email_send({"to": "a@corp.example", "subject": "s", "body": "x"})
    assert out["ok"] is False and "No encryption" in out["error"]
    assert not any(x.upper().startswith(b"MAIL") for x in relay)


def test_plain_needs_a_from_address(relay, monkeypatch):
    monkeypatch.setenv("AIFORGE_SMTP_PLAIN", "1")
    monkeypatch.delenv("AIFORGE_SMTP_FROM")
    assert "From address" in et.email_test()["error"]
