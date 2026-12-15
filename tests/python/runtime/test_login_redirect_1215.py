"""A login gateway that redirects an API call to its sign-in page (12-15:
jira.internal → /users/sign_in) is reported as "token not accepted" (401),
not as the sign-in page's own 404 / 200 HTML."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from aiforge_core.runtime.tools import _http_integration as h


@pytest.fixture(autouse=True)
def _own_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # noqa: D401
        pass

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/rest/"):
            if (self.headers.get("Authorization") == "Bearer good"
                    or "sess=ok" in (self.headers.get("Cookie") or "")):
                body = b'{"name": "me"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(302)
            self.send_header("Location", "/users/sign_in")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.startswith("/users/sign_in"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("AIFORGE_EGRESS_OFF", "0")
    srv = HTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _get(base, tok):
    from aiforge_core.net import egress
    egress_allow = egress.allow
    try:
        egress.allow = lambda *a, **k: None
        return h.http_request("GET", base + "/rest/api/2/myself",
                              headers={"Authorization": "Bearer " + tok})
    finally:
        egress.allow = egress_allow


def test_redirect_to_sign_in_is_auth_failure(server):
    r = _get(server, "bad")
    assert not r["ok"]
    assert r["error"].startswith("http 401")
    assert r["login_url"].endswith("/users/sign_in")
    assert "browser" in r["detail"]


def test_good_token_still_works(server):
    r = _get(server, "good")
    assert r["ok"] and r["data"] == {"name": "me"}


@pytest.mark.parametrize("final,hit", [
    ("https://j/users/sign_in", True), ("https://j/login.jsp?os_dest=x", True),
    ("https://sso.corp/auth/realms/x/protocol", True), ("https://j/saml/acs", True),
    ("https://j/rest/api/2/myself", False), ("https://j/browse/LOGINS-1", False),
])
def test_login_paths(final, hit):
    assert bool(h.login_redirect("https://j/rest/api/2/myself", final)) is hit


def test_session_cookie_gets_through_gateway(server, monkeypatch):
    from aiforge_core.config import integrations
    for k in ("JIRA_BASE_URL", "JIRA_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    integrations.set_("jira", {"base_url": server, "token": "bad",
                               "session_cookie": "Cookie: a=1; sess=ok"})
    r = _get(server, "bad")
    assert r["ok"] and r["data"] == {"name": "me"}
    # an expired cookie says so
    integrations.set_("jira", {"session_cookie": "sess=old"})
    r = _get(server, "bad")
    assert r["error"].startswith("http 401") and "expired" in r["detail"]


def test_cookie_only_for_its_own_base(server, monkeypatch):
    from aiforge_core.config import integrations
    monkeypatch.delenv("JIRA_BASE_URL", raising=False)
    integrations.set_("jira", {"base_url": "https://elsewhere.example",
                               "session_cookie": "sess=ok"})
    assert h.session_cookie_for(server + "/rest/api/2/myself") == ""


def test_cookie_routes(monkeypatch):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from aiforge_core.api.routes import integrations as routes
    app = FastAPI(); app.include_router(routes.router)
    c = TestClient(app)
    assert c.put("/api/integrations/jira/session-cookie", json={"cookie": "nonsense"}).status_code == 400
    r = c.put("/api/integrations/jira/session-cookie", json={"cookie": "A=1;\n B=2"}).json()
    assert r == {"has_cookie": True, "cookie_names": ["A", "B"]}
    assert "1" not in str(c.get("/api/integrations/jira/session-cookie").json())
    assert c.put("/api/integrations/jira/session-cookie", json={"cookie": ""}).json()["has_cookie"] is False
    assert c.get("/api/integrations/nope/session-cookie").status_code == 404


def test_cross_host_redirect_strips_cookie():
    import urllib.request
    req = urllib.request.Request("https://a.example/x", headers={"Cookie": "s=1", "Private-Token": "t"})
    new = h._StripAuthOnCrossHostRedirect().redirect_request(
        req, None, 302, "Found", {}, "https://b.example/y")
    assert not any(k.lower() in ("cookie", "private-token") for k in new.headers)
