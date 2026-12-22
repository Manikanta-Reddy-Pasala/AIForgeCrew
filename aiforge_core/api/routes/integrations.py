"""Integration config routes — Confluence / Jira / GitLab / Sonar /
Black Duck / Email.

Read / persist / test each integration's connection settings (secrets kept
write-only). Extracted from api.py (APIRouter split).
"""
from __future__ import annotations

import os

from fastapi import APIRouter
from pydantic import BaseModel

from aiforge_core.api._shared import env_truthy as _env_truthy

router = APIRouter()


def _tls_get(stored: dict) -> dict:
    """The integration's "Don't verify TLS certificate" flag (``net.tls``).
    ``tls_no_verify`` — NOT the older ``insecure_tls``, which means "pin this
    endpoint's certificate" and still verifies."""
    return {"tls_no_verify": bool(stored.get("tls_no_verify"))}


def _tls_patch(patch: dict, body) -> dict:
    v = getattr(body, "tls_no_verify", None)
    if v is not None:
        patch["tls_no_verify"] = bool(v)
    return patch


# The path each card's Test connection calls (relative to its Base URL).
_TEST_PATH = {"jira": "/rest/api/2/myself", "confluence": "/rest/api/space",
              "gitlab": "/api/v4/user", "sonar": "/api/authentication/validate",
              "blackduck": "/api/tokens/authenticate"}


def _proxy_for(url: str) -> str:
    """The HTTP(S) proxy urllib will route ``url`` through, or ""."""
    import urllib.parse
    import urllib.request
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
        proxies = urllib.request.getproxies()
        scheme = urllib.parse.urlsplit(url).scheme or "https"
        px = proxies.get(scheme) or ""
        if px and host and not urllib.request.proxy_bypass(host):
            return px
    except Exception:  # noqa: BLE001
        pass
    return ""


def _explain_404(result: dict, scope: str) -> dict:
    """``http 404`` from a Test connection is never a bad token (that is 401 /
    403): the request reached something that does not serve that path. Say
    which URL was tried and what usually causes it."""
    base = str(result.get("base_url") or "")
    if not base:
        try:
            from aiforge_core.config import integrations
            base = str((integrations.get(scope) or {}).get("base_url") or "")
        except Exception:  # noqa: BLE001
            base = ""
    url = base.rstrip("/") + _TEST_PATH.get(scope, "")
    result["url"] = url
    px = _proxy_for(url)
    causes = []
    if px:
        causes.append(f"the request goes through the proxy {px} (HTTPS_PROXY in "
                      "AIForge's environment) — add this host to NO_PROXY if it "
                      "is internal")
    causes.append("the Base URL path is wrong (a missing context path such as "
                  "/jira or /confluence, or an extra one such as /wiki on Server)")
    causes.append("a VPN / SSO gateway in front of the server answers instead of it")
    result["hint"] = (f"The server answered 404 Not Found for {url} — that is "
                      "not a token problem (a bad token gives 401/403). Likely: "
                      + "; ".join(causes) + ". Open that URL in a browser on this "
                      "machine to check.")
    return result


_ENV_PREFIX = {"jira": "JIRA", "confluence": "CONFLUENCE", "gitlab": "GITLAB",
               "sonar": "SONAR", "blackduck": "BLACKDUCK"}


def _what_was_used(result: dict, scope: str) -> dict:
    """Say WHICH base URL / token the test used. Env vars beat the Settings
    form, so a token pasted in the UI is silently ignored while
    ``{PREFIX}_TOKEN`` is set in AIForge's environment — name that, and show
    the last 4 characters of the token actually sent so it can be compared."""
    prefix = _ENV_PREFIX.get(scope)
    if not prefix:
        return result
    try:
        from aiforge_core.config import integrations
        stored = integrations.get(scope) or {}
    except Exception:  # noqa: BLE001
        stored = {}
    env = [f"{prefix}_{k}" for k in ("BASE_URL", "TOKEN", "USER")
           if (os.environ.get(f"{prefix}_{k}") or "").strip()]
    token = ((os.environ.get(f"{prefix}_TOKEN") or stored.get("token") or "")
             .strip())
    if token:
        result["token_used"] = "…" + token[-4:] if len(token) > 8 else "(short)"
    if env:
        result["env_override"] = env
        ui_tok = str(stored.get("token") or "").strip()
        note = (f"AIForge is using {', '.join(env)} from its environment "
                "(run.sh / .env / docker env), which overrides what you saved in "
                "this form")
        if "TOKEN" in " ".join(env) and ui_tok and ui_tok != token:
            note += " — the token you pasted here is NOT the one being sent"
        note += (f". Remove {', '.join(env)} from the environment and restart, "
                 "or update it there.")
        result["hint"] = note + (" " + result["hint"] if result.get("hint") else "")
    return result


def _friendly(result: dict, scope: str) -> dict:
    """A certificate failure in a Test-connection result says how to fix it;
    a 404 says which URL was tried and why that is not the token."""
    if not isinstance(result, dict):
        return result
    import logging
    logging.getLogger("aiforge.integrations").info(
        "integration test %s → ok=%s error=%r base_url=%r auth=%s", scope,
        result.get("ok"), result.get("error"), result.get("base_url"),
        result.get("auth"))
    if str(result.get("error") or "").startswith("http 404"):
        _explain_404(result, scope)
    if not result.get("ok"):
        _what_was_used(result, scope)
    from aiforge_core.net import tls
    for key in ("error", "detail"):
        if isinstance(result.get(key), str):
            result[key] = tls.friendly_error(result[key], scope)
    for side in ("smtp", "imap"):
        sub = result.get(side)
        if isinstance(sub, dict) and isinstance(sub.get("error"), str):
            sub["error"] = tls.friendly_error(sub["error"], scope)
    return result


class _ConfluenceCfg(BaseModel):
    base_url: str | None = None
    token: str | None = None       # write-only; omitted on read
    user: str | None = None
    insecure_tls: bool | None = None
    tls_no_verify: bool | None = None   # "Don't verify TLS certificate" (net.tls)
    default_space: str | None = None   # auto-applied when a call omits `space`


@router.get("/api/integrations/confluence")
def integrations_confluence_get() -> dict:
    """Current Confluence settings (token masked). Reflects env override."""
    from aiforge_core.config import integrations
    stored = integrations.get("confluence")
    env_token = bool(os.environ.get("CONFLUENCE_TOKEN"))
    return {
        "base_url": os.environ.get("CONFLUENCE_BASE_URL") or stored.get("base_url", ""),
        "user": os.environ.get("CONFLUENCE_USER") or stored.get("user", ""),
        "insecure_tls": bool(stored.get("insecure_tls")),
        **_tls_get(stored),
        "has_token": env_token or bool(stored.get("token")),
        "default_space": os.environ.get("CONFLUENCE_DEFAULT_SPACE")
        or stored.get("default_space", ""),
        "env_managed": bool(os.environ.get("CONFLUENCE_BASE_URL") or env_token),
    }


@router.put("/api/integrations/confluence")
def integrations_confluence_set(body: _ConfluenceCfg) -> dict:
    """Persist Confluence settings. An empty/omitted token keeps the existing
    one (so re-saving the form doesn't wipe the secret)."""
    from aiforge_core.config import integrations
    patch: dict = {}
    if body.base_url is not None:
        patch["base_url"] = body.base_url.strip().rstrip("/")
    if body.user is not None:
        patch["user"] = body.user.strip()
    if body.insecure_tls is not None:
        patch["insecure_tls"] = bool(body.insecure_tls)
    if body.default_space is not None:
        patch["default_space"] = body.default_space.strip()
    if body.token:                       # only overwrite when a new token is given
        patch["token"] = body.token.strip()
    integrations.set_("confluence", _tls_patch(patch, body))
    return integrations_confluence_get()


@router.post("/api/integrations/confluence/test")
def integrations_confluence_test() -> dict:
    """Live connectivity + auth check against the configured Confluence."""
    from aiforge_core.runtime.tools.confluence import confluence_test
    return _friendly(confluence_test(), "confluence")


class _JiraCfg(BaseModel):
    base_url: str | None = None
    token: str | None = None       # write-only; omitted on read
    user: str | None = None
    insecure_tls: bool | None = None
    tls_no_verify: bool | None = None
    default_project: str | None = None  # auto-applied when a call omits `project`


@router.get("/api/integrations/jira")
def integrations_jira_get() -> dict:
    """Current Jira settings (token masked). Reflects env override."""
    from aiforge_core.config import integrations
    stored = integrations.get("jira")
    env_token = bool(os.environ.get("JIRA_TOKEN"))
    return {
        "base_url": os.environ.get("JIRA_BASE_URL") or stored.get("base_url", ""),
        "user": os.environ.get("JIRA_USER") or stored.get("user", ""),
        "insecure_tls": bool(stored.get("insecure_tls")),
        **_tls_get(stored),
        "has_token": env_token or bool(stored.get("token")),
        "default_project": os.environ.get("JIRA_DEFAULT_PROJECT")
        or stored.get("default_project", ""),
        "env_managed": bool(os.environ.get("JIRA_BASE_URL") or env_token),
    }


@router.put("/api/integrations/jira")
def integrations_jira_set(body: _JiraCfg) -> dict:
    """Persist Jira settings. An empty/omitted token keeps the existing one
    (so re-saving the form doesn't wipe the secret)."""
    from aiforge_core.config import integrations
    patch: dict = {}
    if body.base_url is not None:
        patch["base_url"] = body.base_url.strip().rstrip("/")
    if body.user is not None:
        patch["user"] = body.user.strip()
    if body.insecure_tls is not None:
        patch["insecure_tls"] = bool(body.insecure_tls)
    if body.default_project is not None:
        patch["default_project"] = body.default_project.strip()
    if body.token:                       # only overwrite when a new token is given
        patch["token"] = body.token.strip()
    integrations.set_("jira", _tls_patch(patch, body))
    return integrations_jira_get()


@router.post("/api/integrations/jira/test")
def integrations_jira_test() -> dict:
    """Live connectivity + auth check against the configured Jira."""
    from aiforge_core.runtime.tools.jira import jira_test
    return _friendly(jira_test(), "jira")


class _GitlabCfg(BaseModel):
    base_url: str | None = None
    token: str | None = None       # write-only; omitted on read
    project: str | None = None     # default project (id or "group/proj")
    oauth: bool | None = None      # token sent as Bearer instead of PRIVATE-TOKEN
    insecure_tls: bool | None = None
    tls_no_verify: bool | None = None


@router.get("/api/integrations/gitlab")
def integrations_gitlab_get() -> dict:
    """Current GitLab settings (token masked). Reflects env override."""
    from aiforge_core.config import integrations
    stored = integrations.get("gitlab")
    env_token = bool(os.environ.get("GITLAB_TOKEN"))
    return {
        "base_url": os.environ.get("GITLAB_BASE_URL") or stored.get("base_url", ""),
        "project": os.environ.get("GITLAB_PROJECT") or stored.get("project", ""),
        "oauth": bool(stored.get("oauth")),
        "insecure_tls": bool(stored.get("insecure_tls")),
        **_tls_get(stored),
        "has_token": env_token or bool(stored.get("token")),
        "env_managed": bool(os.environ.get("GITLAB_BASE_URL") or env_token),
    }


@router.put("/api/integrations/gitlab")
def integrations_gitlab_set(body: _GitlabCfg) -> dict:
    """Persist GitLab settings. An empty/omitted token keeps the existing one
    (so re-saving the form doesn't wipe the secret)."""
    from aiforge_core.config import integrations
    patch: dict = {}
    if body.base_url is not None:
        patch["base_url"] = body.base_url.strip().rstrip("/")
    if body.project is not None:
        patch["project"] = body.project.strip()
    if body.oauth is not None:
        patch["oauth"] = bool(body.oauth)
    if body.insecure_tls is not None:
        patch["insecure_tls"] = bool(body.insecure_tls)
    if body.token:                       # only overwrite when a new token is given
        patch["token"] = body.token.strip()
    integrations.set_("gitlab", _tls_patch(patch, body))
    return integrations_gitlab_get()


@router.post("/api/integrations/gitlab/test")
def integrations_gitlab_test() -> dict:
    """Live connectivity + auth check against the configured GitLab."""
    from aiforge_core.runtime.tools.gitlab import gitlab_test
    return _friendly(gitlab_test(), "gitlab")


class _ScanCfg(BaseModel):
    base_url: str | None = None
    token: str | None = None       # write-only; omitted on read
    tls_no_verify: bool | None = None   # "Don't verify TLS certificate" (net.tls)


def _scan_get(name: str, prefix: str) -> dict:
    """Current settings of a scan server (token masked). Reflects env override."""
    from aiforge_core.config import integrations
    stored = integrations.get(name)
    env_token = bool(os.environ.get(f"{prefix}_TOKEN"))
    env_url = os.environ.get(f"{prefix}_BASE_URL")
    return {
        "base_url": env_url or stored.get("base_url", ""),
        "has_token": env_token or bool(stored.get("token")),
        "env_managed": bool(env_url or env_token),
        **_tls_get(stored),
    }


def _scan_set(name: str, prefix: str, body: _ScanCfg) -> dict:
    """Persist a scan server's settings. An empty/omitted token keeps the
    existing one (so re-saving the form doesn't wipe the secret)."""
    from aiforge_core.config import integrations
    patch: dict = {}
    if body.base_url is not None:
        patch["base_url"] = body.base_url.strip().rstrip("/")
    if body.token:
        # No token has whitespace in it. A pasted line break inside one would
        # reach an HTTP header, and the refusal would quote the token back.
        patch["token"] = "".join(body.token.split())
    integrations.set_(name, _tls_patch(patch, body))
    return _scan_get(name, prefix)


@router.get("/api/integrations/sonar")
def integrations_sonar_get() -> dict:
    return _scan_get("sonar", "SONAR")


@router.put("/api/integrations/sonar")
def integrations_sonar_set(body: _ScanCfg) -> dict:
    return _scan_set("sonar", "SONAR", body)


@router.post("/api/integrations/sonar/test")
def integrations_sonar_test() -> dict:
    """Live connectivity + token check against the configured SonarQube."""
    from aiforge_core.runtime.tools.sonar import sonar_test
    return _friendly(sonar_test(), "sonar")


@router.get("/api/integrations/blackduck")
def integrations_blackduck_get() -> dict:
    return _scan_get("blackduck", "BLACKDUCK")


@router.put("/api/integrations/blackduck")
def integrations_blackduck_set(body: _ScanCfg) -> dict:
    return _scan_set("blackduck", "BLACKDUCK", body)


@router.post("/api/integrations/blackduck/test")
def integrations_blackduck_test() -> dict:
    """Live connectivity + token check against the configured Black Duck."""
    from aiforge_core.runtime.tools.blackduck import blackduck_test
    return _friendly(blackduck_test(), "blackduck")


class _EmailCfg(BaseModel):
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None   # write-only; omitted on read
    smtp_from: str | None = None
    smtp_starttls: bool | None = None
    smtp_plain: bool | None = None      # no encryption, no login (internal relay)
    imap_host: str | None = None
    imap_port: int | None = None
    imap_user: str | None = None
    imap_password: str | None = None   # write-only; omitted on read
    imap_ssl: bool | None = None
    tls_no_verify: bool | None = None   # "Don't verify TLS certificate" (net.tls)


@router.get("/api/integrations/email")
def integrations_email_get() -> dict:
    """Current Email (SMTP/IMAP) settings (passwords masked). Reflects env
    override — an env-set host/password wins over the stored value."""
    from aiforge_core.config import integrations
    stored = integrations.get("email")
    env_smtp_pw = bool(os.environ.get("AIFORGE_SMTP_PASSWORD"))
    env_imap_pw = bool(os.environ.get("AIFORGE_IMAP_PASSWORD"))
    env_managed = bool(
        os.environ.get("AIFORGE_SMTP_HOST") or os.environ.get("AIFORGE_IMAP_HOST")
        or env_smtp_pw or env_imap_pw)
    return {
        "smtp_host": os.environ.get("AIFORGE_SMTP_HOST") or stored.get("smtp_host", ""),
        "smtp_port": int(os.environ.get("AIFORGE_SMTP_PORT") or stored.get("smtp_port") or 587),
        "smtp_user": os.environ.get("AIFORGE_SMTP_USER") or stored.get("smtp_user", ""),
        "smtp_from": os.environ.get("AIFORGE_SMTP_FROM") or stored.get("smtp_from", ""),
        "smtp_starttls": _env_truthy("AIFORGE_SMTP_STARTTLS")
                         if os.environ.get("AIFORGE_SMTP_STARTTLS") else bool(stored.get("smtp_starttls", True)),
        "smtp_plain": _env_truthy("AIFORGE_SMTP_PLAIN")
                      if os.environ.get("AIFORGE_SMTP_PLAIN") else bool(stored.get("smtp_plain", False)),
        "imap_host": os.environ.get("AIFORGE_IMAP_HOST") or stored.get("imap_host", ""),
        "imap_port": int(os.environ.get("AIFORGE_IMAP_PORT") or stored.get("imap_port") or 993),
        "imap_user": os.environ.get("AIFORGE_IMAP_USER") or stored.get("imap_user", ""),
        "imap_ssl": _env_truthy("AIFORGE_IMAP_SSL")
                    if os.environ.get("AIFORGE_IMAP_SSL") else bool(stored.get("imap_ssl", True)),
        "has_smtp_password": env_smtp_pw or bool(stored.get("smtp_password")),
        "has_imap_password": env_imap_pw or bool(stored.get("imap_password")),
        "env_managed": env_managed,
        **_tls_get(stored),
    }


@router.put("/api/integrations/email")
def integrations_email_set(body: _EmailCfg) -> dict:
    """Persist Email (SMTP/IMAP) settings. An empty/omitted password keeps the
    existing one (so re-saving the form doesn't wipe the secret)."""
    from aiforge_core.config import integrations
    from aiforge_core.net.mail_exit import split_host
    patch: dict = {}
    for f in ("smtp_host", "smtp_user", "smtp_from", "imap_host", "imap_user"):
        v = getattr(body, f)
        if v is not None:
            # A URL or host:port is saved as the bare name: as typed it would
            # not resolve ("Name or service not known").
            patch[f] = split_host(v)[0] if f.endswith("_host") else v.strip()
    for f in ("smtp_port", "imap_port"):
        v = getattr(body, f)
        if v is not None:
            patch[f] = int(v)
    for f in ("smtp_starttls", "smtp_plain", "imap_ssl"):
        v = getattr(body, f)
        if v is not None:
            patch[f] = bool(v)
    if body.smtp_password:               # only overwrite when a new secret is given
        patch["smtp_password"] = body.smtp_password
    if body.imap_password:
        patch["imap_password"] = body.imap_password
    integrations.set_("email", _tls_patch(patch, body))
    return integrations_email_get()


@router.post("/api/integrations/email/test")
def integrations_email_test() -> dict:
    """Live connectivity + auth check against the configured SMTP/IMAP."""
    from aiforge_core.runtime.tools.email_tool import email_test
    return _friendly(email_test(), "email")


# ── Connection log (every Jira / Confluence / GitLab / Sonar / Black Duck call)
@router.get("/api/integrations/log")
def integrations_log(limit: int = 200, integration: str = "") -> dict:
    from aiforge_core.runtime.tools import integration_log
    return {"entries": integration_log.tail(limit, integration),
            "path": str(integration_log.path())}


@router.delete("/api/integrations/log")
def integrations_log_clear() -> dict:
    from aiforge_core.runtime.tools import integration_log
    integration_log.clear()
    return {"ok": True}


# ── Browser session cookie (when a sign-in gateway refuses the token) ──────
_COOKIE_SCOPES = ("jira", "confluence", "gitlab", "sonar", "blackduck")


class _CookieBody(BaseModel):
    cookie: str = ""


@router.get("/api/integrations/{name}/session-cookie")
def integrations_cookie_get(name: str) -> dict:
    """Whether a browser session cookie is saved (never the value)."""
    from fastapi import HTTPException
    from aiforge_core.config import integrations
    if name not in _COOKIE_SCOPES:
        raise HTTPException(404, "unknown integration")
    v = str((integrations.get(name) or {}).get("session_cookie") or "")
    names = [p.split("=", 1)[0].strip() for p in v.split(";") if "=" in p]
    return {"has_cookie": bool(v), "cookie_names": names[:20]}


@router.put("/api/integrations/{name}/session-cookie")
def integrations_cookie_set(name: str, body: _CookieBody) -> dict:
    """Save (or, with an empty value, remove) the browser session cookie sent
    with every request to this integration."""
    from fastapi import HTTPException
    from aiforge_core.config import integrations
    from aiforge_core.runtime.tools._http_integration import clean_cookie
    if name not in _COOKIE_SCOPES:
        raise HTTPException(404, "unknown integration")
    v = clean_cookie(body.cookie)
    if v and "=" not in v:
        raise HTTPException(400, "that is not a Cookie value (expected name=value; name2=value2)")
    if len(v) > 16_000:
        raise HTTPException(400, "cookie too long")
    integrations.set_(name, {"session_cookie": v})
    return integrations_cookie_get(name)


class _GatewayLoginBody(BaseModel):
    user: str = ""
    password: str = ""


@router.get("/api/integrations/{name}/gateway-login")
def integrations_gateway_get(name: str) -> dict:
    """Saved sign-in for the gateway in front of this server (no password)."""
    from fastapi import HTTPException
    from aiforge_core.runtime.tools import gateway_login
    if name not in _COOKIE_SCOPES:
        raise HTTPException(404, "unknown integration")
    return gateway_login.status(name)


@router.post("/api/integrations/{name}/gateway-login")
def integrations_gateway_sign_in(name: str, body: _GatewayLoginBody) -> dict:
    """Sign in through the server's sign-in page with username + password and
    keep the session; AIForge signs in again by itself when it expires. An
    empty password reuses the saved one."""
    from fastapi import HTTPException
    from aiforge_core.runtime.tools import gateway_login
    if name not in _COOKIE_SCOPES:
        raise HTTPException(404, "unknown integration")
    saved = gateway_login._conf(name)
    user = body.user.strip() or saved.get("gateway_user", "")
    password = body.password or saved.get("gateway_password", "")
    try:
        r = gateway_login.sign_in(name, user, password)
    except gateway_login.LoginError as exc:
        return {"ok": False, "error": str(exc), **gateway_login.status(name)}
    return {**r, **gateway_login.status(name)}


@router.delete("/api/integrations/{name}/gateway-login")
def integrations_gateway_forget(name: str) -> dict:
    from fastapi import HTTPException
    from aiforge_core.runtime.tools import gateway_login
    if name not in _COOKIE_SCOPES:
        raise HTTPException(404, "unknown integration")
    return gateway_login.forget(name)

