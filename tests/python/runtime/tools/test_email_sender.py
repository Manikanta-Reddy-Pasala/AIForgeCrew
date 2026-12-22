"""Who mail is from. A corporate login (DOMAIN\\user) is no address: the
connection test passed and every send was refused by Exchange."""
from __future__ import annotations

import smtplib
import socket
import threading

import pytest

from aiforge_core.actions.sources.email import EmailActionsSource
from aiforge_core.runtime.tools import email_search
from aiforge_core.runtime.tools import email_tool as et
from tests.python.actions.mailfakes import FakeMailServer, mail

OWN = "ravi.sharma@acme.io"


@pytest.fixture
def exchange(monkeypatch):
    """Answers like Exchange: takes mail only from the login's own address.
    Refuses another one after the text, a non-address at once."""
    ls = socket.create_server(("127.0.0.1", 0))
    sent: list[bytes] = []

    def serve(c):
        with c, c.makefile("rb") as f:
            c.sendall(b"220 ex\r\n")
            frm, text = b"", None
            for line in f:
                if text is not None:
                    if line != b".\r\n":
                        text += line
                        continue
                    ok = frm == OWN.encode()
                    if ok:
                        sent.append(text)
                    c.sendall(b"250 queued\r\n" if ok else
                              b"550 5.7.60 SMTP; Client does not have permissions to send as this sender\r\n")
                    text = None
                    continue
                cmd = line[:4].upper()
                if cmd == b"MAIL":
                    frm = line[line.index(b"<") + 1:line.index(b">")]
                    c.sendall(b"250 ok\r\n" if b"@" in frm else b"501 5.1.7 Invalid address\r\n")
                elif cmd == b"DATA":
                    text = b""
                    c.sendall(b"354 go\r\n")
                elif cmd == b"QUIT":
                    c.sendall(b"221 bye\r\n")
                    return
                else:
                    c.sendall(b"250 ok\r\n")

    def run():
        while True:
            try:
                threading.Thread(target=serve, args=(ls.accept()[0],), daemon=True).start()
            except OSError:
                return
    threading.Thread(target=run, daemon=True).start()
    monkeypatch.setattr(smtplib.SMTP, "starttls", lambda self, **k: (220, b""))
    monkeypatch.setattr(smtplib.SMTP, "login", lambda self, u, p: (235, b"ok"))
    monkeypatch.setattr("aiforge_core.net.egress.allow", lambda *a, **k: None)
    monkeypatch.setattr(et, "_stored", dict)
    monkeypatch.setattr(et, "_OWN", {})
    for v in ("AIFORGE_SMTP_FROM", "AIFORGE_SMTP_PLAIN", "AIFORGE_SMTP_STARTTLS",
              "AIFORGE_IMAP_HOST", "AIFORGE_IMAP_USER", "AIFORGE_SSH_PROXY"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("AIFORGE_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("AIFORGE_SMTP_PORT", str(ls.getsockname()[1]))
    monkeypatch.setenv("AIFORGE_SMTP_USER", "ACME\\ravi")
    monkeypatch.setenv("AIFORGE_SMTP_PASSWORD", "x")
    yield sent
    ls.close()


@pytest.fixture
def mailbox(monkeypatch):
    srv = FakeMailServer({"Sent Items": [mail("s1@x", frm=f"Ravi <{OWN}>", subject="a")]},
                         sent_name="Sent Items")
    srv.login = lambda u, p: ("OK", [b""])
    srv.logout = lambda: ("BYE", [b""])
    monkeypatch.setenv("AIFORGE_IMAP_HOST", "imap.acme.io")
    monkeypatch.setattr(et, "_imap_connect", lambda c: srv)
    return srv


def send():
    return et.email_send({"to": "bob@acme.io", "subject": "hi", "body": "x"})


@pytest.mark.parametrize("login", ["ACME\\ravi", "ravi", "ravi@acme.io"])
def test_the_address_is_found_in_the_sent_folder(exchange, mailbox, monkeypatch, login):
    monkeypatch.setenv("AIFORGE_SMTP_USER", login)
    out = send()
    assert out["ok"] and out["from"] == OWN
    assert len(exchange) == 1 and f"From: {OWN}".encode() in exchange[0]
    assert et.email_test()["smtp"]["ok"] and len(exchange) == 1      # the test sends nothing


def test_without_a_known_address_test_and_send_both_say_what_to_fill_in(exchange):
    for error in (send()["error"], et.email_test()["error"]):
        assert "5.1.7" in error and "From address" in error
    assert not exchange


def test_a_typed_from_is_never_replaced(exchange, mailbox, monkeypatch):
    monkeypatch.setenv("AIFORGE_SMTP_FROM", "team@acme.io")
    out = send()
    assert not out["ok"] and "may not send as team@acme.io" in out["error"]


def test_relay_refusal_says_to_log_in():
    e = smtplib.SMTPRecipientsRefused({"b@x.io": (550, b"5.7.54 SMTP; Unable to relay")})
    assert "username and password" in et._send_error(e, OWN)


def test_sent_from_and_the_scan_identity(exchange, mailbox):
    assert email_search.sent_from(mailbox) == OWN
    assert OWN in EmailActionsSource({}, {}).identity()["emails"]
