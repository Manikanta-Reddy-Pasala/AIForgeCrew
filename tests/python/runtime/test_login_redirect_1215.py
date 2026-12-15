"""A login gateway that redirects an API call to its sign-in page (12-15:
jira.internal → /users/sign_in) is reported as "token not accepted" (401),
not as the sign-in page's own 404 / 200 HTML."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from aiforge_core.runtime.tools import _http_integration as h


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # noqa: D401
        pass

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/rest/"):
            if self.headers.get("Authorization") == "Bearer good":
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
