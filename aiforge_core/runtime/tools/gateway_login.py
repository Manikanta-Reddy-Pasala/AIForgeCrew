"""Sign in through a login page that sits in front of an on-prem server.

Some estates put a sign-in gateway in front of Jira / Confluence / GitLab:
every API call without the gateway's own session is redirected to its
sign-in page (``/users/sign_in``, ``/login`` …), whatever token or Basic
credentials it carries. A browser gets through because it holds that
session. This module does what the browser does, without a browser:

1. request the integration's test URL and follow the redirect to the
   sign-in page,
2. find the form with a password field, keep its hidden fields (CSRF token
   and the like), fill the username and password,
3. submit it with a cookie jar, follow the redirects,
4. check the API now answers, and save the session cookies for this
   integration (the same ``session_cookie`` the manual field uses).

``_http_integration.http_request`` calls :func:`relogin` once when a call is
redirected to a sign-in page and credentials are saved, then retries — so an
expired session renews itself.

Not covered: a sign-in that needs a second factor (OTP, push) or runs only
in JavaScript. Those report a clear error; the manual cookie field still works.
"""
from __future__ import annotations

import html.parser
import http.cookiejar
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("aiforge.integrations")

_TEST_PATH = {"jira": "/rest/api/2/myself", "confluence": "/rest/api/space",
              "gitlab": "/api/v4/user", "sonar": "/api/authentication/validate",
              "blackduck": "/api/current-user"}
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/131.0 Safari/537.36")
_LOCKS: dict[str, threading.Lock] = {}
_LAST_TRY: dict[str, float] = {}
_MIN_GAP_S = 30          # never hammer a sign-in page (account lockout)


class LoginError(RuntimeError):
    pass


# ───────────────────────────── form parsing ─────────────────────────────

class _Forms(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "form":
            self._cur = {"action": a.get("action", ""),
                         "method": (a.get("method") or "get").lower(),
                         "inputs": []}
            self.forms.append(self._cur)
        elif tag in ("input", "button") and self._cur is not None:
            self._cur["inputs"].append({
                "tag": tag, "name": a.get("name", ""),
                "type": (a.get("type") or ("submit" if tag == "button" else "text")).lower(),
                "value": a.get("value", ""),
                "checked": "checked" in a, "id": a.get("id", ""),
                "autocomplete": a.get("autocomplete", "").lower()})

    def handle_endtag(self, tag):
        if tag == "form":
            self._cur = None


def _login_form(page: str) -> dict | None:
    p = _Forms()
    try:
        p.feed(page)
    except Exception:  # noqa: BLE001
        return None
    for f in p.forms:
        if any(i["type"] == "password" and i["name"] for i in f["inputs"]):
            return f
    return None


def _user_field(inputs: list[dict]) -> str:
    named = [i for i in inputs if i["name"] and i["type"] in ("text", "email", "")]
    for i in named:
        key = (i["name"] + " " + i["id"] + " " + i["autocomplete"]).lower()
        if any(w in key for w in ("user", "login", "email", "name", "account", "j_username")):
            return i["name"]
    return named[0]["name"] if named else ""


def build_post(form: dict, user: str, password: str) -> dict:
    """The fields to submit: hidden inputs kept, username/password filled,
    one submit button's value if it has a name (some servers need it)."""
    data: dict = {}
    ufield = _user_field(form["inputs"])
    if not ufield:
        raise LoginError("the sign-in form has no username field")
    sent_submit = False
    for i in form["inputs"]:
        n, t = i["name"], i["type"]
        if not n:
            continue
        if t == "password":
            data[n] = password
        elif n == ufield:
            data[n] = user
        elif t == "hidden":
            data[n] = i["value"]
        elif t == "checkbox":
            if i["checked"] or "remember" in n.lower() or n.lower() == "os_cookie":
                data[n] = i["value"] or "1"
        elif t == "submit" and not sent_submit and i["value"]:
            data[n] = i["value"]
            sent_submit = True
    return data


# ───────────────────────────── sign-in ─────────────────────────────

def _conf(name: str) -> dict:
    from aiforge_core.config import integrations
    from . import _http_integration as h
    c = h.integration_conf(name, name.upper())
    stored = integrations.get(name) or {}
    c["gateway_user"] = str(stored.get("gateway_user") or "").strip()
    c["gateway_password"] = str(stored.get("gateway_password") or "")
    return c


def _ctx(c: dict, url: str):
    from . import _http_integration as h
    return h.ssl_context(c.get("insecure_tls", True), c.get("ca_bundle", ""), url)


def _egress_ok(url: str) -> None:
    from aiforge_core.net import egress
    refusal = egress.allow("integration", url, method="GET")   # a credential exchange
    if refusal is not None:
        raise LoginError(f"refused by AIForge egress: {refusal.get('error')}")


def _cookie_header(jar: http.cookiejar.CookieJar, host: str) -> str:
    host = host.lower()
    out = []
    for ck in jar:
        d = (ck.domain or "").lstrip(".").lower()
        if d and (host == d or host.endswith("." + d)):
            out.append(f"{ck.name}={ck.value}")
    return "; ".join(out)


def sign_in(name: str, user: str | None = None, password: str | None = None,
            *, save: bool = True, timeout: int = 25) -> dict:
    """Sign in through the gateway for integration ``name``. Returns
    ``{"ok": True, "cookies": [names]}`` or raises :class:`LoginError`."""
    from aiforge_core.config import integrations
    from . import _http_integration as h
    c = _conf(name)
    user = (user if user is not None else c["gateway_user"]).strip()
    password = password if password is not None else c["gateway_password"]
    base = c.get("base_url") or ""
    if not base:
        raise LoginError(f"{name} has no Base URL")
    if not user or not password:
        raise LoginError("username and password are needed to sign in")
    test_url = base + _TEST_PATH.get(name, "/")
    host = urllib.parse.urlsplit(test_url).hostname or ""
    jar = http.cookiejar.CookieJar()
    handlers: list = [urllib.request.HTTPCookieProcessor(jar)]
    ctx = _ctx(c, test_url)
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    hdr = {"User-Agent": _UA, "Accept": "text/html,application/xhtml+xml,*/*"}

    def _open(url: str, data: bytes | None = None, extra: dict | None = None):
        _egress_ok(url)
        req = urllib.request.Request(url, data=data, headers={**hdr, **(extra or {})},
                                     method="POST" if data is not None else "GET")
        try:
            r = opener.open(req, timeout=timeout)
            return r.status, r.geturl(), r.read(400_000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            try:
                body = e.read(400_000).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                body = ""
            return e.code, e.geturl(), body
        except (OSError, ValueError) as e:
            raise LoginError(f"could not reach {url}: {e}") from e

    # 1. land on the sign-in page
    _, page_url, page = _open(test_url)
    if not h.login_redirect(test_url, page_url):
        _, page_url, page = _open(base + "/users/sign_in")
    form = _login_form(page)
    if form is None:
        # The page builds its form in JavaScript, or hands off to an SSO page:
        # do it in a real (headless) browser instead.
        return _finish(name, user, password, host, save,
                       browser_sign_in(c, test_url, user, password, timeout=60))
    # 2. submit it
    action = urllib.parse.urljoin(page_url, form["action"] or page_url)
    if urllib.parse.urlsplit(action).scheme not in ("http", "https"):
        raise LoginError("the sign-in form posts somewhere AIForge will not follow")
    fields = build_post(form, user, password)
    body = urllib.parse.urlencode(fields).encode()
    if form["method"] == "post":
        _, after_url, after = _open(action, body, {
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": f"{urllib.parse.urlsplit(page_url).scheme}://"
                      f"{urllib.parse.urlsplit(page_url).netloc}",
            "Referer": page_url})
    else:
        _, after_url, after = _open(action + ("&" if "?" in action else "?")
                                    + body.decode())
    # 3. does the API answer now?
    status, final, _ = _open(test_url, extra={"Accept": "application/json"})
    if h.login_redirect(test_url, final) or status in (401, 403):
        still_form = _login_form(after) is not None
        raise LoginError(
            "signed in, but the server still sends AIForge to the sign-in page"
            + (" — the username or password was not accepted, or a second "
               "factor (OTP) is required" if still_form else
               " — the sign-in may need a second step AIForge cannot do"))
    cookie = _cookie_header(jar, host)
    return _finish(name, user, password, host, save, (cookie, status))


def _finish(name: str, user: str, password: str, host: str, save: bool,
            got: "tuple[str, int]") -> dict:
    from aiforge_core.config import integrations
    cookie, status = got
    if not cookie:
        raise LoginError("the sign-in set no session cookie for " + host)
    if save:
        integrations.set_(name, {"session_cookie": cookie,
                                 "gateway_user": user,
                                 "gateway_password": password,
                                 "gateway_login_at": int(time.time())})
    log.info("gateway sign-in for %s as %s ok (%d cookies, api %s)",
             name, user, cookie.count("=") , status)
    return {"ok": True, "status": status,
            "cookies": [p.split("=", 1)[0] for p in cookie.split("; ")]}


# ───────────────────────── sign-in in a real browser ─────────────────────────

_USER_SEL = ("input[type=email]:visible, input[autocomplete=username]:visible, "
             "input[name*=user i]:visible, input[name*=login i]:visible, "
             "input[name*=email i]:visible, input[id*=user i]:visible, "
             "input[type=text]:visible")
_PASS_SEL = "input[type=password]:visible"
_SUBMIT_SEL = ("button[type=submit]:visible, input[type=submit]:visible, "
               "button:visible:has-text('Sign in'), button:visible:has-text('Log in'), "
               "button:visible:has-text('Next'), button:visible:has-text('Continue')")


def _shot_path(host: str) -> str:
    import os
    from aiforge_core.config.paths import config_dir   # type: ignore
    d = os.path.join(str(config_dir()), "logs")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"sign-in-{host or 'server'}.png")


def browser_sign_in(c: dict, test_url: str, user: str, password: str,
                    *, timeout: int = 60) -> "tuple[str, int]":
    """Sign in with headless Chromium (JavaScript sign-in pages, SSO hand-offs,
    username-then-password steps). Returns (cookie header, API status).
    Runs in its own thread: Playwright's sync API refuses a thread that
    already has an event loop."""
    box: dict = {}

    def _run() -> None:
        try:
            box["ok"] = _browser_sign_in(c, test_url, user, password, timeout)
        except BaseException as exc:  # noqa: BLE001 — handed back below
            box["err"] = exc

    t = threading.Thread(target=_run, name="gateway-sign-in", daemon=True)
    t.start()
    t.join(timeout + 30)
    if t.is_alive():
        raise LoginError("the browser sign-in did not finish in time")
    if "err" in box:
        e = box["err"]
        raise e if isinstance(e, LoginError) else LoginError(f"browser sign-in failed: {e}")
    return box["ok"]


def _browser_sign_in(c: dict, test_url: str, user: str, password: str,
                     timeout: int) -> "tuple[str, int]":
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise LoginError("this sign-in page needs a browser and Playwright is not "
                         "installed — use the browser session cookie instead") from exc
    from aiforge_core.net import egress
    from . import _http_integration as h
    host = (urllib.parse.urlsplit(test_url).hostname or "").lower()
    blocked: list[str] = []

    def _route(route) -> None:
        u = route.request.url
        rh = (urllib.parse.urlsplit(u).hostname or "").lower()
        if rh == host or rh.endswith("." + host) or u.startswith(("data:", "blob:")):
            return route.continue_()
        if egress.allow("web", u, method="GET") is None:
            return route.continue_()
        if rh not in blocked:
            blocked.append(rh)
        return route.abort()

    ms = timeout * 1000
    with sync_playwright() as pw:
        try:
            # No HTTPS auto-upgrade: a plain-http sign-in form would be
            # re-sent as https and silently never submit.
            browser = _launch(pw)
        except Exception as exc:  # noqa: BLE001
            raise LoginError(f"could not start the headless browser: {exc}") from exc
        try:
            ctx = browser.new_context(ignore_https_errors=True, user_agent=_UA)
            ctx.route("**/*", _route)
            page = ctx.new_page()
            page.set_default_timeout(min(ms, 20_000))
            page.goto(test_url, wait_until="domcontentloaded", timeout=ms)
            _settle(page)
            for _step in range(4):                   # user → (next) → password → submit
                pw_box = page.locator(_PASS_SEL).first
                has_pw = pw_box.count() > 0
                u_box = page.locator(_USER_SEL).first
                if u_box.count() > 0 and not (u_box.input_value() or "").strip():
                    u_box.fill(user)
                    try:
                        valid = u_box.evaluate("e => e.checkValidity()")
                    except Exception:  # noqa: BLE001
                        valid = True
                    if not valid:
                        kind = u_box.get_attribute("type") or "text"
                        raise LoginError(
                            f"the sign-in page did not accept '{user}' as the "
                            + ("username — it wants an email address" if kind == "email"
                               else "username") + "; enter it the way you type it there")
                if not has_pw and u_box.count() == 0:
                    break                              # no sign-in fields left
                if has_pw:
                    pw_box.fill(password)
                before = page.url
                btn = page.locator(_SUBMIT_SEL).first
                if btn.count() > 0:
                    btn.click()
                else:
                    (pw_box if has_pw else u_box).press("Enter")
                _settle(page, before)
                if has_pw:
                    # one more round only if a NEW password step appeared (rare)
                    if page.locator(_PASS_SEL).count() == 0:
                        break
            resp = page.goto(test_url, wait_until="domcontentloaded", timeout=ms)
            status = resp.status if resp else 0
            final = page.url
            if h.login_redirect(test_url, final) or status in (401, 403):
                why = _visible_error(page)
                shot = ""
                try:
                    shot = _shot_path(host)
                    page.screenshot(path=shot, full_page=True)
                except Exception:  # noqa: BLE001
                    shot = ""
                msg = "the browser sign-in did not get through"
                if blocked:
                    msg += (f" — the sign-in goes through {', '.join(blocked)}, which "
                            "AIForge's Egress settings refuse; allow it in Settings → Egress")
                elif why:
                    msg += f" — the page says: {why}"
                else:
                    msg += (" — wrong username/password, or the sign-in needs a "
                            "one-time code")
                if shot:
                    msg += f". Screenshot of where it stopped: {shot}"
                raise LoginError(msg)
            cookies = ctx.cookies(test_url)
            cookie = "; ".join(f"{k['name']}={k['value']}" for k in cookies)
            return cookie, status
        finally:
            browser.close()


def _launch(pw):
    """Headless Chromium; installs the browser build once if it is missing
    (same rule as the browse tool)."""
    args = {"headless": True, "args": [
        # No HTTPS auto-upgrade: a plain-http sign-in form would be re-sent as
        # https and silently never submit.
        "--disable-features=HttpsUpgrades,HttpsFirstBalancedModeAutoEnable"]}
    try:
        return pw.chromium.launch(**args)
    except Exception as exc:  # noqa: BLE001
        from . import browser as _b
        msg = str(exc).lower()
        if not (_b._browser_install_allowed()
                and any(h in msg for h in _b._BROWSER_MISSING_HINTS)):
            raise
        err = _b._install_chromium()
        if err:
            raise RuntimeError(f"chromium install failed: {err}") from exc
        return pw.chromium.launch(**args)


def _settle(page, before: str = "") -> None:
    try:
        if before:
            page.wait_for_url(lambda u: u != before, timeout=10_000)
    except Exception:  # noqa: BLE001 — same-page steps do not navigate
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:  # noqa: BLE001
        pass


def _visible_error(page) -> str:
    try:
        for sel in ("[role=alert]", ".alert", ".error", ".flash-alert",
                    ".flash-error", "#error", ".aui-message-error"):
            el = page.locator(sel).first
            if el.count() > 0:
                t = " ".join((el.inner_text() or "").split())
                if t:
                    return t[:200]
    except Exception:  # noqa: BLE001
        pass
    return ""


def relogin(name: str) -> bool:
    """Renew the saved session after a redirect to the sign-in page. At most
    one attempt per integration per 30 s (account lockout). True = renewed."""
    try:
        c = _conf(name)
    except Exception:  # noqa: BLE001
        return False
    if not c.get("gateway_user") or not c.get("gateway_password"):
        return False
    lock = _LOCKS.setdefault(name, threading.Lock())
    with lock:
        now = time.monotonic()
        if now - _LAST_TRY.get(name, -1e9) < _MIN_GAP_S:
            return False
        _LAST_TRY[name] = now
        try:
            sign_in(name)
            return True
        except LoginError as exc:
            log.warning("gateway sign-in for %s failed: %s", name, exc)
            return False


def status(name: str) -> dict:
    from aiforge_core.config import integrations
    s = integrations.get(name) or {}
    return {"has_login": bool(s.get("gateway_user") and s.get("gateway_password")),
            "user": s.get("gateway_user") or "",
            "last_login_at": s.get("gateway_login_at") or 0}


def forget(name: str) -> dict:
    from aiforge_core.config import integrations
    integrations.set_(name, {"gateway_user": "", "gateway_password": "",
                             "session_cookie": "", "gateway_login_at": 0})
    _LAST_TRY.pop(name, None)
    return status(name)
