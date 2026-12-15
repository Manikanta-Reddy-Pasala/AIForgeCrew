"""Shared HTTP plumbing for the Confluence / Jira / GitLab chat tools.

All three speak JSON over urllib with the same soft-error contract; only the
auth headers, base path and per-product error enrichment differ. This module
owns the common bits — truthiness, an insecure-TLS context, and the
request → parse → soft-error loop — so the tool modules don't triplicate them.

Each tool keeps its own ``_conf`` / ``_headers`` / ``_base`` (auth + URL shape)
and calls :func:`http_request` with a fully-built URL and headers.
"""
from __future__ import annotations

import json
import re
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

# Atlassian (Confluence / Jira DC) explains an auth denial in these response
# headers (CAPTCHA challenge, expired/invalid token, SSO, …). GitLab doesn't,
# so it passes ``capture_headers=()``.
ATLASSIAN_DENIED_HEADERS = (
    "X-Authentication-Denied-Reason", "WWW-Authenticate", "X-Seraph-LoginReason",
)


def truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def integration_conf(name: str, env_prefix: str, *,
                     str_fields: "tuple[tuple[str, str], ...]" = (),
                     bool_fields: "tuple[tuple[str, str], ...]" = ()) -> dict:
    """Resolve a jira/confluence/gitlab config: env var WINS, else the
    UI/chat-persisted store. Shared so the three tools don't triplicate the
    env-or-store + token-strip + insecure-TLS-by-default logic.

    Always returns ``base_url`` (trailing slash stripped), ``token`` (whitespace
    stripped — a stray newline in an auth header yields a 401), ``ca_bundle``
    and ``insecure_tls``.

    ``insecure_tls`` DEFAULTS TO TRUE: these integrations hit internal, often
    self-signed, endpoints and the UI toggle was removed, so an unset
    ``{PREFIX}_INSECURE_TLS`` skips verification. **Know what that costs** — the
    integration's bearer token then travels over a connection whose certificate
    nobody checked, so an on-path attacker on the route to your Jira can take
    it. Prefer ``{PREFIX}_CA_BUNDLE`` (or ``AIFORGE_CA_BUNDLE``): verification
    stays ON, anchored to the internal CA, which handles the self-signed case
    without the exposure. ``{PREFIX}_INSECURE_TLS=0`` also forces verification.

    ``str_fields`` = extra ``(key, ENV)`` string fields (e.g.
    ``("default_project", "JIRA_DEFAULT_PROJECT")``); ``bool_fields`` = extra
    ``(key, ENV)`` booleans (env truthy OR stored truthy, e.g. gitlab ``oauth``).
    """
    try:
        from aiforge_core.config import integrations
        stored = integrations.get(name)
    except Exception:  # noqa: BLE001
        stored = {}

    def _s(key: str, env: str) -> str:
        return (os.environ.get(env) or stored.get(key) or "").strip()

    _ins = os.environ.get(f"{env_prefix}_INSECURE_TLS")
    conf = {
        "base_url": _s("base_url", f"{env_prefix}_BASE_URL").rstrip("/"),
        "token": _s("token", f"{env_prefix}_TOKEN"),
        # Unset means SKIP VERIFY (operator's call, restored deliberately):
        # these integrations point at internal, often self-signed, endpoints
        # and the UI toggle for this was removed. `{PREFIX}_INSECURE_TLS=0`
        # turns verification on, and `{PREFIX}_CA_BUNDLE` is the better answer
        # — it keeps verification ON and anchors it to the internal CA.
        "insecure_tls": (_ins is None and not _shared_ca()) or truthy(_ins),
        "ca_bundle": (_s("ca_bundle", f"{env_prefix}_CA_BUNDLE")
                      or _shared_ca()),
    }
    for key, env in str_fields:
        conf[key] = _s(key, env)
    for key, env in bool_fields:
        conf[key] = truthy(os.environ.get(env, "")) or bool(stored.get(key))
    return conf


def same_origin(url: str, base: str) -> bool:
    """Do ``url`` and ``base`` name the same host and port?

    For a link that arrives from outside (a CI job log, the model): an
    integration's token goes only to the server the operator configured."""
    import urllib.parse
    try:
        a, b = urllib.parse.urlsplit(str(url or "")), urllib.parse.urlsplit(base or "")
        if not a.hostname or not b.hostname:
            return False
        return (a.hostname.lower() == b.hostname.lower()
                and (a.port or _default_port(a.scheme))
                == (b.port or _default_port(b.scheme)))
    except ValueError:
        return False


def _default_port(scheme: str) -> int:
    return 80 if (scheme or "").lower() == "http" else 443


def _shared_ca() -> str:
    """The estate-wide CA bundle (AIFORGE_CA_BUNDLE / SSL_CERT_FILE /
    REQUESTS_CA_BUNDLE), or "". One var covers Jira, Confluence, GitLab, the
    model endpoint and every subprocess — see ``net.ca``."""
    from aiforge_core.net import ca
    return ca.bundle() or ""


def ssl_context(insecure_tls: bool, ca_bundle: str = "", url: str = ""):
    """The TLS context for an integration call, in order of preference:

    * ``ca_bundle`` set → verification stays ON, anchored to that CA. The right
      answer for a self-signed internal Jira/Confluence/GitLab when the
      operator has the internal CA to hand.
    * ``insecure_tls`` → verification stays ON, anchored to THAT ENDPOINT'S own
      certificate, pinned on first use (``net.trust``). It used to mean
      CERT_NONE, which sent the integration's auth token over a connection
      nobody had authenticated — the flag meant "this host is self-signed", and
      it now does what that should have meant all along.
    * otherwise → None, meaning urllib's own default verification.

    Above all of these: the operator's explicit "Don't verify TLS certificate"
    for this integration (or globally) — see ``net.tls`` — returns an
    UNVERIFIED context. ``url`` is how the integration is identified.
    """
    from aiforge_core.net import tls as _tls
    if _tls.off_for_url(url or None):
        return _tls.unverified_context()
    if ca_bundle:
        try:
            return ssl.create_default_context(cafile=ca_bundle)
        except OSError as exc:      # ssl.SSLError derives from OSError
            # A bad path must not silently downgrade to "no verification".
            raise ValueError(
                f"CA bundle {ca_bundle!r} could not be loaded: {exc}") from exc
    if insecure_tls:
        from aiforge_core.net import ssl as _nssl
        return _nssl.insecure_context(url or None)
    return None


def _http_error_envelope(exc: "urllib.error.HTTPError",
                         capture_headers: tuple) -> dict:
    """The soft-error envelope for an HTTPError — ``detail`` is the first 500
    chars of the body, and any ``capture_headers`` present surface as
    ``denied_reason``."""
    detail = ""
    try:
        detail = exc.read(2000).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        pass
    out = {"ok": False, "error": f"http {exc.code}", "detail": detail[:500]}
    hdrs = getattr(exc, "headers", None)
    if hdrs is not None:
        for hk in capture_headers:
            hv = hdrs.get(hk)
            if hv:
                out.setdefault("denied_reason", f"{hk}: {hv}")
    return out


def _http_success_envelope(raw: bytes, body_cap: int, parse_json: bool) -> dict:
    """The success envelope. ``read(body_cap + 1)`` is one byte past the cap so
    truncation is DETECTABLE downstream (a caller taking ``data[-n:]`` believing
    it had the end of a file otherwise got the middle with no way to know)."""
    truncated = len(raw) > body_cap
    text = raw[:body_cap].decode("utf-8", "replace")
    out = {"ok": True, "data": text}
    if truncated:
        # The CAP, in bytes — named for what it holds ("truncated_bytes" would
        # read as a count of dropped bytes, which nobody here knows).
        out["body_cap_hit"] = body_cap
    if not parse_json or not text.strip():
        if parse_json and not text.strip():
            out["data"] = {}       # empty body (e.g. 204) → {}
        return out
    try:
        out["data"] = json.loads(text)
    except ValueError:
        pass
    return out


def http_request(method: str, url: str, *, headers: dict,
                 body: dict | None = None, timeout: int = 20,
                 body_cap: int = 200_000, context=None,
                 capture_headers: tuple[str, ...] = (),
                 parse_json: bool = True,
                 credential_exchange: bool = False,
                 raw: bytes | None = None) -> dict:
    """See :func:`_http_request_once`. When the call is redirected to a
    sign-in page and a gateway username/password is saved for this
    integration, sign in again (``gateway_login.relogin``) and retry ONCE."""
    kw = dict(headers=headers, body=body, timeout=timeout, body_cap=body_cap,
              context=context, capture_headers=capture_headers,
              parse_json=parse_json, credential_exchange=credential_exchange,
              raw=raw)
    out = _http_request_once(method, url, **kw)
    if out.get("login_url"):
        try:
            from . import gateway_login, integration_log as _ilog
            name = _ilog.integration_of(url)
            if name and name != "?" and gateway_login.relogin(name):
                return _http_request_once(method, url, **kw)
        except Exception:  # noqa: BLE001 — a failed renew keeps the first answer
            pass
    return out


def _http_request_once(method: str, url: str, *, headers: dict,
                 body: dict | None = None, timeout: int = 20,
                 body_cap: int = 200_000, context=None,
                 capture_headers: tuple[str, ...] = (),
                 parse_json: bool = True,
                 credential_exchange: bool = False,
                 raw: bytes | None = None) -> dict:
    """Issue one JSON request and return the soft-error envelope.

    Returns ``{"ok": True, "data": <json|str|{}>}`` on success (an empty body —
    e.g. 204 No Content — yields ``data={}``), or ``{"ok": False, "error": …}``
    on any HTTP/transport error. A non-JSON body that hit ``body_cap`` also
    carries ``body_cap_hit`` — the CAP that was reached, not a count of dropped
    bytes.

    ``parse_json=False`` returns the body as text untouched. Endpoints that serve
    plain text (a CI job log) must use it: the speculative ``json.loads`` turns a
    log that happens to BE json into a dict, and an empty body into ``{}``. Never
    raises.

    ``credential_exchange=True`` marks a POST that sends the integration's own
    token and nothing else, to get a session token back (Black Duck). The
    egress policy then judges it as the read it serves. Never pass a ``body``
    with it.
    """
    # EGRESS POLICY. This is the single entry point for Jira, Confluence and
    # GitLab, so one check here covers all three — including the case the
    # approval gate never covered: an UNATTENDED run (ticket pipeline, cron
    # job) has no approver, so tool_gate degrades ASK to allow and a write
    # would go out with nobody watching.
    from aiforge_core.net import egress as _egress
    if credential_exchange and body is not None:
        return {"ok": False, "error": "a credential exchange carries no body"}
    from . import integration_log as _ilog
    import time as _time
    t0 = _time.monotonic()
    refusal = _egress.allow("integration", url,
                            method="GET" if credential_exchange else method)
    if refusal is not None:
        _ilog.record(method=method, url=url, headers=headers, context=context,
                     started=t0, error=f"refused by AIForge egress: "
                     f"{refusal.get('error')}")
        return refusal
    # ``raw`` = a body that is already encoded (a multipart file upload);
    # otherwise ``body`` is sent as JSON.
    if raw is not None:
        data = raw
    else:
        data = json.dumps(body).encode("utf-8") if body is not None else None
    cookie = session_cookie_for(url)
    if cookie and not any(k.lower() == "cookie" for k in headers):
        headers = {**headers, "Cookie": cookie}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    if cookie:
        # A session cookie must never follow a redirect to another host.
        handlers: list = [_StripAuthOnCrossHostRedirect()]
        if context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=context))
        _open = urllib.request.build_opener(*handlers).open
        _kw: dict = {}
    else:
        _open, _kw = urllib.request.urlopen, {"context": context}
    try:
        with _open(req, timeout=timeout, **_kw) as r:
            raw = r.read(body_cap + 1)
            status = getattr(r, "status", None)
            final = getattr(r, "geturl", lambda: "")() or ""
    except urllib.error.HTTPError as exc:
        login = login_redirect(url, getattr(exc, "url", "") or "")
        env = (_login_refusal(url, login, bool(cookie)) if login
               else _http_error_envelope(exc, capture_headers))
        _ilog.record(method=method, url=url, headers=headers, context=context,
                     started=t0, status=exc.code, error=env.get("error", ""),
                     detail=env.get("detail", ""),
                     final_url=getattr(exc, "url", "") or "",
                     denied=env.get("denied_reason", ""))
        return env
    except (OSError, ValueError) as exc:
        err = _transport_error(exc, url)
        _ilog.record(method=method, url=url, headers=headers, context=context,
                     started=t0, error=err)
        return {"ok": False, "error": err}
    login = login_redirect(url, final)
    if login:
        env = _login_refusal(url, login, bool(cookie))
        _ilog.record(method=method, url=url, headers=headers, context=context,
                     started=t0, status=status, error=env["error"],
                     final_url=login)
        return env
    _ilog.record(method=method, url=url, headers=headers, context=context,
                 started=t0, status=status, final_url=final or "")
    return _http_success_envelope(raw, body_cap, parse_json)


_LOGIN_PATH = re.compile(
    r"/(users/sign_in|sign_?in|log_?in(\.jsp|\.action)?|signon|sso|saml|"
    r"oauth2?/authori[sz]e|auth/realms|adfs|idp)(/|$|\?|#|\.)", re.I)


def login_redirect(url: str, final_url: str) -> str:
    """The sign-in page a request was redirected to, or "".

    A login gateway (SSO proxy, Okta/Keycloak/ADFS, a site's own sign-in
    page) answers a request it does not accept by REDIRECTING to its login
    page instead of saying 401. urllib follows that, so the caller saw the
    login page's own status (often 404 or 200 HTML) — "http 404" for what is
    really "your token was not accepted"."""
    if not final_url or final_url == url:
        return ""
    try:
        path = urllib.parse.urlsplit(final_url).path or ""
    except ValueError:
        return ""
    return final_url if _LOGIN_PATH.search(path + "/") else ""


def _login_refusal(url: str, final_url: str, had_cookie: bool = False) -> dict:
    if had_cookie:
        return {"ok": False,
                "error": "http 401 (redirected to a sign-in page)",
                "login_url": final_url,
                "detail": (f"The server sent AIForge to its sign-in page "
                           f"({final_url}) even with the saved browser session "
                           "cookie: the session has expired or the cookie is "
                           "incomplete. Copy a fresh Cookie value from the "
                           "browser and save it again.")}
    return {"ok": False,
            "error": "http 401 (redirected to a sign-in page)",
            "login_url": final_url,
            "detail": (f"The server sent AIForge to its sign-in page "
                       f"({final_url}) instead of answering {url}: the token "
                       "was not accepted. A browser works because it carries "
                       "your login session; AIForge only has the token. Fix: "
                       "in this integration's card use \"Sign in through the "
                       "sign-in page\" (username + password; AIForge keeps "
                       "and renews the session), or paste a browser session "
                       "cookie, or "
                       "check the token is valid for this server and of the "
                       "type it accepts (e.g. a Jira Personal Access Token).")}


def _transport_error(exc: BaseException, url: str) -> str:
    """The error text for a failed connection — a certificate failure says
    how to fix it (CA bundle, or the integration's "Don't verify TLS")."""
    from aiforge_core.net import tls as _tls
    return _tls.friendly_error(exc, url=url)


_SECRET_HEADERS = frozenset({"authorization", "cookie", "private-token"})


def session_cookie_for(url: str) -> str:
    """The browser session cookie the operator saved for the integration
    ``url`` belongs to ("" when none). Used when a sign-in gateway in front
    of the server accepts only a logged-in browser session, not the token."""
    try:
        from . import integration_log as _ilog
        from aiforge_core.config import integrations
        name = _ilog.integration_of(url)
        if not name or name == "?":
            return ""
        stored = integrations.get(name) or {}
        base = str(stored.get("base_url") or "").rstrip("/")
        env_base = os.environ.get(f"{name.upper()}_BASE_URL", "").rstrip("/")
        if not ((base and url.startswith(base)) or (env_base and url.startswith(env_base))):
            return ""
        return clean_cookie(str(stored.get("session_cookie") or ""))
    except Exception:  # noqa: BLE001
        return ""


def clean_cookie(raw: str) -> str:
    """A pasted Cookie value, normalised: a leading "Cookie:" dropped, line
    breaks removed (they would split the HTTP header)."""
    v = " ".join((raw or "").split())
    if v.lower().startswith("cookie:"):
        v = v[7:].strip()
    return v


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """A 3xx that crosses hosts must NOT carry the Authorization header — the
    default opener re-sends it everywhere, leaking the Bearer/PAT token to a
    redirect target (a poisoned attachment URL → credential exfiltration)."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            try:
                oh = urllib.parse.urlsplit(req.full_url).hostname
                nh = urllib.parse.urlsplit(newurl).hostname
                if oh != nh:
                    for store in (new.headers, getattr(new, "unredirected_hdrs", {})):
                        for k in [k for k in store
                                  if k.lower() in _SECRET_HEADERS]:
                            store.pop(k, None)
            except Exception:  # noqa: BLE001
                pass
        return new


def http_get_bytes(url: str, *, headers: dict, timeout: int = 20,
                   cap: int = 5 * 1024 * 1024, context=None,
                   allow_host: str | None = None) -> dict:
    """Fetch raw bytes (e.g. an image attachment). Returns ``{ok, bytes}`` or
    ``{ok: False, error}``. Caps the body, strips auth on cross-host redirects,
    and (when ``allow_host`` is given) refuses a URL on a different host than the
    configured integration — so a model-supplied/poisoned attachment URL can't
    SSRF an internal host or exfiltrate the token. Never raises."""
    if allow_host:
        try:
            h = urllib.parse.urlsplit(url).hostname
            if h and h.lower() != allow_host.lower():
                # Not the egress list: this pins a CREDENTIALED fetch to the
                # integration's own host so the token never goes elsewhere.
                # Named "host_not_allowed" it was classed as an egress block
                # and the model told the user to add the host in Settings →
                # Egress — which cannot help, and is wrong with allow-all on.
                return {"ok": False, "error": "foreign_host_refused", "host": h,
                        "hint": (f"{h} is not the integration's own host "
                                 f"({allow_host}); its credentials are only "
                                 "sent there. Ask the user for the file.")}
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "bad_url"}
    # ...and the egress policy regardless. `allow_host` is OPTIONAL, so it
    # protects only the callers that remember it — the next one that forgets
    # fetches an attacker's URL with the integration's Authorization header
    # attached. This check does not depend on the caller being careful.
    from aiforge_core.net import egress as _egress
    _ref = _egress.allow("integration", url)
    if _ref is not None:
        return _ref
    req = urllib.request.Request(url, headers=headers, method="GET")
    handlers = [_StripAuthOnCrossHostRedirect()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)
    from . import integration_log as _ilog
    import time as _time
    t0 = _time.monotonic()
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read(cap + 1)
            _ilog.record(method="GET", url=url, headers=headers, context=context,
                         started=t0, status=getattr(r, "status", None),
                         final_url=getattr(r, "geturl", lambda: "")() or "")
    except urllib.error.HTTPError as exc:
        _ilog.record(method="GET", url=url, headers=headers, context=context,
                     started=t0, status=exc.code, error=f"http {exc.code}")
        return {"ok": False, "error": f"http {exc.code}"}
    except (OSError, ValueError) as exc:
        err = _transport_error(exc, url)
        _ilog.record(method="GET", url=url, headers=headers, context=context,
                     started=t0, error=err)
        return {"ok": False, "error": err}
    if len(raw) > cap:
        return {"ok": False, "error": "too_large", "limit": cap}
    return {"ok": True, "bytes": raw}


__all__ = ["truthy", "ssl_context", "http_request", "http_get_bytes",
           "ATLASSIAN_DENIED_HEADERS"]
