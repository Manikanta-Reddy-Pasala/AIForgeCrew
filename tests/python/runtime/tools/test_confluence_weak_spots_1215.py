"""Confluence weak spots (12-15): Test connection no longer goes green for an
anonymous visitor; attachment upload uses the shared sender (connection log,
saved session cookie, sign-in redirect detection)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from aiforge_core.config import integrations

STATE = {"anon": False, "gateway": False, "posts": []}


class _C(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _j(self, obj, code=200, extra=()):
        b = json.dumps(obj).encode()
        self.send_response(code)
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _gate(self):
        if STATE["gateway"] and "sess=ok" not in (self.headers.get("Cookie") or ""):
            self.send_response(302)
            self.send_header("Location", "/users/sign_in")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        return False

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/users/sign_in"):
            return self._j({}, 404)
        if self._gate():
            return None
        if self.path.startswith("/rest/api/space"):
            return self._j({"results": [{"key": "ENG"}]})
        if self.path.startswith("/rest/api/user/current"):
            if STATE["anon"]:
                return self._j({"type": "anonymous"})
            return self._j({"type": "known", "username": "mani", "displayName": "Mani"})
        return self._j({}, 404)

    def do_POST(self):  # noqa: N802
        if self._gate():
            return None
        n = int(self.headers.get("Content-Length") or 0)
        STATE["posts"].append((self.path, self.headers.get("Content-Type"),
                               self.headers.get("X-Atlassian-Token"),
                               self.headers.get("Authorization"), self.rfile.read(n)))
        if b"dup.png" in STATE["posts"][-1][4]:
            return self._j({"message": "Cannot add a new attachment with same file name"}, 400)
        return self._j({"results": [{"id": "att1"}]})


@pytest.fixture()
def conf(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    for k in ("CONFLUENCE_BASE_URL", "CONFLUENCE_TOKEN", "CONFLUENCE_USER"):
        monkeypatch.delenv(k, raising=False)
    from aiforge_core.net import egress
    monkeypatch.setattr(egress, "allow", lambda *a, **k: None)
    STATE.update(anon=False, gateway=False, posts=[])
    srv = HTTPServer(("127.0.0.1", 0), _C)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    integrations.set_("confluence", {"base_url": base, "token": "PAT"})
    yield base
    srv.shutdown()


def test_test_connection_names_the_user(conf):
    from aiforge_core.runtime.tools.confluence import confluence_test
    r = confluence_test()
    assert r["ok"] and r["user"] == "Mani"


def test_anonymous_visitor_is_not_green(conf):
    from aiforge_core.runtime.tools.confluence import confluence_test
    STATE["anon"] = True
    r = confluence_test()
    assert not r["ok"] and "anonymous" in r["error"]


def test_upload_goes_through_shared_sender(conf):
    from aiforge_core.runtime.tools.confluence import _media
    r = _media._upload_attachment("42", "a.png", b"PNGDATA", "image/png")
    assert r == {"ok": True, "filename": "a.png"}
    path, ctype, xtok, auth, body = STATE["posts"][-1]
    assert path == "/rest/api/content/42/child/attachment"
    assert ctype.startswith("multipart/form-data; boundary=") and xtok == "nocheck"
    assert auth == "Bearer PAT" and b"PNGDATA" in body
    from aiforge_core.runtime.tools import integration_log
    assert any("/child/attachment" in str(e.get("url")) for e in integration_log.tail(20))


def test_upload_same_name_is_ok(conf):
    from aiforge_core.runtime.tools.confluence import _media
    r = _media._upload_attachment("42", "dup.png", b"x")
    assert r["ok"] and r["note"] == "exists"


def test_upload_behind_gateway_uses_session_and_reports_redirect(conf):
    from aiforge_core.runtime.tools.confluence import _media
    STATE["gateway"] = True
    r = _media._upload_attachment("42", "a.png", b"x")
    assert not r["ok"] and r["error"].startswith("http 401") and r["login_url"]
    integrations.set_("confluence", {"session_cookie": "sess=ok"})
    assert _media._upload_attachment("42", "a.png", b"x")["ok"]
