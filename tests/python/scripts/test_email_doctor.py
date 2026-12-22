"""tools/email_doctor.py: what it reads off a mail server, and the settings it
says to use. Fake SMTP servers on loopback; nothing leaves the machine."""
from __future__ import annotations

import importlib.util
import socket
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("email_doctor", REPO / "tools" / "email_doctor.py")
ed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ed)


def _row(port, **kw):
    base = {"port": port, "open": True, "smtp": True, "starttls": False, "implicit": port == 465,
            "auth": "", "auth_plain": "", "cert": "", "error": ""}
    return {**base, **kw}


def _conf(**kw):
    base = {"host": "h", "port": 587, "user": "me@corp.example", "from": "me@corp.example",
            "password": True, "starttls": True, "plain": False, "no_verify": False}
    return {**base, **kw}


RELAY = _row(25)
LOGIN = _row(587, starttls=True, auth="LOGIN PLAIN")


@pytest.mark.parametrize("rows,conf,says", [
    ([LOGIN], _conf(), None),
    ([LOGIN], _conf(starttls=False), "STARTTLS is unchecked"),
    ([RELAY], _conf(port=25), "does not offer it"),
    ([RELAY], _conf(port=25, plain=True), "a username is set"),
    ([RELAY], _conf(port=25, plain=True, user=""), None),
    ([RELAY], _conf(port=25, plain=True, user="", **{"from": ""}), "From address"),
    ([RELAY], _conf(), "saved port 587 does not answer"),
    ([_row(465, auth="LOGIN")], _conf(port=465), "implicit SSL"),
    ([LOGIN], _conf(password=False), "no password"),
    ([_row(25, starttls=True)], _conf(port=25), "offers no login"),
])
def test_judge(rows, conf, says, capsys):
    fits = ed.judge(rows, conf)
    out = capsys.readouterr().out
    assert fits is (says is None)
    assert (says or "fit this server") in out


def test_recommend_prefers_an_encrypted_login():
    assert ed.recommend([RELAY, LOGIN]).startswith("port 587, STARTTLS CHECKED")
    assert ed.recommend([RELAY]).startswith("port 25, No encryption CHECKED, username BLANK")
    assert ed.recommend([_row(587, smtp=False)]) == ""


def test_probe_reads_a_plain_relay_and_a_closed_port():
    ls = socket.create_server(("127.0.0.1", 0))

    def run():
        c, _ = ls.accept()
        with c:
            c.sendall(b"220 relay\r\n")
            c.recv(100)
            c.sendall(b"250-relay\r\n250 SIZE 1\r\n")
    threading.Thread(target=run, daemon=True).start()
    port = ls.getsockname()[1]
    r = ed.probe_port(lambda p: socket.create_connection(("127.0.0.1", p), 5), "127.0.0.1", port)
    ls.close()
    assert r["smtp"] and not r["starttls"] and not r["auth"]
    r = ed.probe_port(lambda p: socket.create_connection(("127.0.0.1", p), 5), "127.0.0.1", port)
    assert not r["open"] and r["error"]


@pytest.mark.parametrize("err,says", [
    ("(535, b'5.7.139 Authentication unsuccessful, basic authentication is disabled')", "Microsoft 365"),
    ("(535, b'5.7.8 authentication failed')", "refused the login"),
    ("[SSL: WRONG_VERSION_NUMBER] wrong version number", "does not match the port"),
    ("host_not_allowed", "Egress allowlist"),
])
def test_error_advice(err, says):
    assert says in ed._error_fix(err)


def test_addresses_are_masked():
    assert ed.mask("ada.lovelace@corp.example refused") == "a***@corp.example refused"
