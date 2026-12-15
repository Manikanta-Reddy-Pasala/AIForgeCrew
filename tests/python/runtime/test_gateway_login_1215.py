"""Sign-in gateway in front of on-prem Jira (12-15): token AND Basic are
redirected to /users/sign_in. AIForge fills the sign-in form itself, keeps
the session, and signs in again when it expires."""
from __future__ import annotations

import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from aiforge_core.runtime.tools import _http_integration as h
from aiforge_core.runtime.tools import gateway_login as gl

STATE = {"valid": "v1", "logins": 0, "mode": "form"}

JS_PAGE = """<html><body><div id=app>loading</div><script>
setTimeout(function(){document.getElementById('app').innerHTML =
'<form action="/users/sign_in" method="post">' +
'<input type="hidden" name="authenticity_token" value="CSRF123">' +
'<input type="text" name="user[login]">' +
'<input type="password" name="user[password]">' +
'<button type="submit">Sign in</button></form>';}, 200);
</script></body></html>"""

STEP1 = """<html><body><form action="/users/sign_in/next" method="post">
<input type="{t}" name="identifier"><button type="submit">Next</button>
</form></body></html>"""

STEP2 = """<html><body><form action="/users/sign_in" method="post">
<input type="hidden" name="authenticity_token" value="CSRF123">
<input type="hidden" name="user[login]" value="{u}">
<input type="password" name="user[password]"><button type="submit">Sign in</button>
</form></body></html>"""

FORM = """<html><body><form action="/users/sign_in" method="post">
<input type="hidden" name="authenticity_token" value="CSRF123">
<input type="text" name="user[login]" id="user_login">
<input type="password" name="user[password]">
<input type="checkbox" name="user[remember_me]" value="1">
<input type="submit" name="commit" value="Sign in">
</form></body></html>"""


class _GW(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _cookies(self):
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                out[k] = v
        return out

    def _send(self, code, body=b"", ctype="text/html", extra=()):
        self.send_response(code)
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        ck = self._cookies()
        if self.path.startswith("/rest/"):
            if ck.get("_gw_session") == STATE["valid"]:
                return self._send(200, b'{"name": "Manikanta.Pasala"}', "application/json")
            return self._send(302, extra=[("Location", "/users/sign_in")])
        if self.path.startswith("/users/sign_in"):
            page = {"form": FORM, "js": JS_PAGE, "steps": STEP1.replace("{t}", "text"),
                    "email": STEP1.replace("{t}", "email")}[STATE["mode"]]
            return self._send(200, page.encode(), extra=[("Set-Cookie", "_gw_pre=1; Path=/")])
        return self._send(200, b"<html>home</html>")

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        f = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
        if self.path.startswith("/users/sign_in/next"):
            return self._send(200, STEP2.replace("{u}", f.get("identifier", "")).encode())
        ok = (f.get("authenticity_token") == "CSRF123"
              and f.get("user[login]") == "mani" and f.get("user[password]") == "pw"
              and self._cookies().get("_gw_pre") == "1")
        if not ok:
            return self._send(200, FORM.encode())
        STATE["logins"] += 1
        return self._send(302, extra=[("Location", "/"),
                                      ("Set-Cookie", f"_gw_session={STATE['valid']}; Path=/; HttpOnly")])


@pytest.fixture()
def gw(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    for k in ("JIRA_BASE_URL", "JIRA_TOKEN", "JIRA_USER"):
        monkeypatch.delenv(k, raising=False)
    from aiforge_core.net import egress
    monkeypatch.setattr(egress, "allow", lambda *a, **k: None)
    STATE.update(valid="v1", logins=0, mode="form")
    gl._LAST_TRY.clear()
    srv = HTTPServer(("127.0.0.1", 0), _GW)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    from aiforge_core.config import integrations
    integrations.set_("jira", {"base_url": base, "token": "pat-that-gateway-ignores"})
    yield base
    srv.shutdown()


def _myself(base):
    return h.http_request("GET", base + "/rest/api/2/myself",
                          headers={"Authorization": "Bearer pat-that-gateway-ignores"})


def test_without_sign_in_it_is_a_login_redirect(gw):
    r = _myself(gw)
    assert r["error"].startswith("http 401") and r["login_url"].endswith("/users/sign_in")
    assert "Sign in through the sign-in page" in r["detail"]


def test_sign_in_then_api_works(gw):
    out = gl.sign_in("jira", "mani", "pw")
    assert out["ok"] and "_gw_session" in out["cookies"]
    r = _myself(gw)
    assert r["ok"] and r["data"]["name"] == "Manikanta.Pasala"
    assert gl.status("jira")["has_login"] and gl.status("jira")["user"] == "mani"


def test_expired_session_renews_by_itself(gw):
    gl.sign_in("jira", "mani", "pw")
    STATE["valid"] = "v2"                 # server ends the session
    r = _myself(gw)
    assert r["ok"], r
    assert STATE["logins"] == 2


def test_relogin_is_rate_limited(gw):
    gl.sign_in("jira", "mani", "pw")
    gl._LAST_TRY["jira"] = 10**12          # a try just happened
    STATE["valid"] = "v3"
    assert _myself(gw)["error"].startswith("http 401")
    assert STATE["logins"] == 1


def test_wrong_password_says_so(gw):
    with pytest.raises(gl.LoginError, match="not accepted"):
        gl.sign_in("jira", "mani", "WRONG")
    assert not gl.status("jira")["has_login"]


def test_routes(gw):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from aiforge_core.api.routes import integrations as routes
    app = FastAPI(); app.include_router(routes.router)
    c = TestClient(app)
    bad = c.post("/api/integrations/jira/gateway-login", json={"user": "mani", "password": "x"}).json()
    assert bad["ok"] is False and bad["error"]
    ok = c.post("/api/integrations/jira/gateway-login", json={"user": "mani", "password": "pw"}).json()
    assert ok["ok"] and ok["has_login"] and "pw" not in str(c.get("/api/integrations/jira/gateway-login").json())
    again = c.post("/api/integrations/jira/gateway-login", json={"user": "", "password": ""}).json()
    assert again["ok"]                     # saved credentials reused
    assert c.delete("/api/integrations/jira/gateway-login").json()["has_login"] is False


def test_jira_login_jsp_form_fields():
    form = gl._login_form("""<form id="login-form" action="/login.jsp" method="post">
      <input type="text" name="os_username" id="login-form-username">
      <input type="password" name="os_password">
      <input type="checkbox" name="os_cookie" value="true">
      <input type="hidden" name="atl_token" value="T">
      <input type="submit" name="login" value="Log In"></form>""")
    d = gl.build_post(form, "u", "p")
    assert d == {"os_username": "u", "os_password": "p", "os_cookie": "true",
                 "atl_token": "T", "login": "Log In"}


def _have_browser() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


browser = pytest.mark.skipif(not _have_browser(), reason="needs Playwright + Chromium")


@browser
def test_javascript_sign_in_page_uses_the_browser(gw):
    STATE["mode"] = "js"
    out = gl.sign_in("jira", "mani", "pw")
    assert out["ok"] and "_gw_session" in out["cookies"]
    assert _myself(gw)["ok"]


@browser
def test_username_then_password_steps(gw):
    STATE["mode"] = "steps"
    out = gl.sign_in("jira", "mani", "pw")
    assert out["ok"]
    assert _myself(gw)["ok"]


@browser
def test_browser_wrong_password_screenshot(gw):
    STATE["mode"] = "js"
    with pytest.raises(gl.LoginError, match="did not get through.*Screenshot"):
        gl.sign_in("jira", "mani", "WRONG")


@browser
def test_email_only_field_says_so(gw):
    STATE["mode"] = "email"
    with pytest.raises(gl.LoginError, match="wants an email address"):
        gl.sign_in("jira", "mani", "pw")
