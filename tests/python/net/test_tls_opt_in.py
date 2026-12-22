"""The explicit "Don't verify TLS certificates" opt-in (``net.tls``).

Off by default; on only when the operator says so — globally (Settings →
Network / AIFORGE_TLS_INSECURE), per integration (``tls_no_verify`` on the
card) or per service scope (llm / web / mcp / memory / github). When on, every
client gets an UNVERIFIED context; when off, a certificate failure reads as
what to do about it.
"""
from __future__ import annotations

import json
import os
import ssl
import time

import pytest

from aiforge_core.net import tls


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    sec = tmp_path / "security"
    sec.mkdir()
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AIFORGE_SECURITY_DIR", str(sec))
    for k in list(os.environ):
        if k.startswith("AIFORGE_TLS_INSECURE"):
            monkeypatch.delenv(k, raising=False)
    for k in ("JIRA_BASE_URL", "GITLAB_BASE_URL", "CONFLUENCE_BASE_URL",
              "SONAR_BASE_URL", "BLACKDUCK_BASE_URL", "AIFORGE_SMTP_HOST",
              "AIFORGE_IMAP_HOST", "AIFORGE_EMAIL", "AIFORGE_CA_BUNDLE",
              "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "AIFORGE_LLM_CA_BUNDLE"):
        monkeypatch.delenv(k, raising=False)
    tls._invalidate()
    yield sec
    tls._invalidate()


def _integrations(sec, data: dict) -> None:
    p = sec / "integrations.json"
    p.write_text(json.dumps(data))
    # A new mtime even on a coarse filesystem clock.
    t = time.time() + 5
    os.utime(p, (t, t))
    tls._invalidate()


def _unverified(ctx) -> bool:
    return (isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_NONE
            and ctx.check_hostname is False)


# ───────────────────────── precedence ─────────────────────────

def test_default_is_verify_on():
    assert tls.verify_enabled() is True
    assert tls.verify_enabled("email") is True
    ctx = tls.ssl_context("email")
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert tls.httpx_verify("jira") is True


def test_global_env_turns_everything_off(monkeypatch):
    monkeypatch.setenv("AIFORGE_TLS_INSECURE", "1")
    for scope in tls.SCOPES:
        assert tls.verify_enabled(scope) is False
    assert _unverified(tls.ssl_context("llm"))
    assert tls.httpx_verify("gitlab") is False
    assert tls.requests_verify("gitlab") is False


def test_global_setting_file_and_live_reload(_isolated):
    assert tls.verify_enabled("web") is True
    tls.save_settings(insecure_all=True)
    assert tls.verify_enabled("web") is False      # no restart
    tls.save_settings(insecure_all=False)
    assert tls.verify_enabled("web") is True


def test_settings_file_edited_by_hand_is_seen(_isolated):
    p = tls.settings_path()
    p.write_text(json.dumps({"insecure_all": False, "scopes": {"mcp": True}}))
    t = time.time() + 7
    os.utime(p, (t, t))
    assert tls.verify_enabled("mcp") is False
    assert tls.verify_enabled("web") is True


def test_service_scope_only_affects_itself(_isolated):
    tls.save_settings(scopes={"llm": True})
    assert tls.verify_enabled("llm") is False
    assert tls.verify_enabled("web") is True
    assert tls.verify_enabled("email") is True


def test_per_integration_flag_is_tls_no_verify_not_insecure_tls(_isolated):
    # insecure_tls is the OLD "pin the certificate" meaning and must not
    # switch verification off.
    _integrations(_isolated, {"jira": {"base_url": "https://jira.corp.example",
                                       "insecure_tls": True}})
    assert tls.verify_enabled("jira") is True
    _integrations(_isolated, {"jira": {"base_url": "https://jira.corp.example",
                                       "tls_no_verify": True}})
    assert tls.verify_enabled("jira") is False
    assert tls.verify_enabled("gitlab") is True


def test_per_scope_env(monkeypatch):
    monkeypatch.setenv("AIFORGE_TLS_INSECURE_EMAIL", "1")
    assert tls.verify_enabled("email") is False
    assert tls.verify_enabled("jira") is True


def test_url_maps_to_integration_scope(_isolated):
    _integrations(_isolated, {
        "gitlab": {"base_url": "https://git.corp.example", "tls_no_verify": True},
        "jira": {"base_url": "https://jira.corp.example"},
        "email": {"smtp_host": "smtp.beamtrail.com", "tls_no_verify": True}})
    assert tls.off_for_url("https://git.corp.example/api/v4/user") is True
    assert tls.off_for_url("https://jira.corp.example/rest") is False
    assert tls.off_for_url("https://smtp.beamtrail.com:587") is True
    assert tls.off_for_url("https://unrelated.example.com/") is False


def test_explicit_insecure_argument():
    assert tls.verify_enabled("llm", insecure=True) is False
    assert _unverified(tls.ssl_context("llm", insecure=True))


def test_warns_once_per_scope(monkeypatch, caplog):
    monkeypatch.setenv("AIFORGE_TLS_INSECURE_WEB", "1")
    tls._warned.discard("web")
    with caplog.at_level("WARNING", logger="aiforge.tls"):
        for _ in range(5):
            tls.verify_enabled("web")
    assert sum("verification is OFF" in r.message for r in caplog.records) == 1


# ───────────────────────── central net.ssl hooks ─────────────────────────

def test_net_ssl_context_for_honours_scope(_isolated):
    from aiforge_core.net import ssl as nssl
    ctx = nssl.context_for("https://models.corp.example/v1", "llm")
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    tls.save_settings(scopes={"llm": True})
    assert _unverified(nssl.context_for("https://models.corp.example/v1", "llm"))
    assert _unverified(nssl.insecure_context("https://models.corp.example/v1", "llm"))
    assert nssl.httpx_verify("https://models.corp.example/v1", scope="llm") is False
    # plain http keeps returning None
    assert nssl.context_for("http://127.0.0.1:1234/v1", "llm") is None


def test_llm_shim_tags_every_call_with_llm_scope(_isolated):
    from aiforge_core.llm import _ssl as lssl
    tls.save_settings(scopes={"llm": True})
    assert _unverified(lssl.context_for("https://brand-new-model.example/v1"))
    assert _unverified(lssl.insecure_context("https://brand-new-model.example/v1"))
    assert lssl.verify_off("https://brand-new-model.example/v1") is True


# ───────────────────────── LLM client: stream + non-stream ─────────────────

def test_llm_post_ctx_stream_and_non_stream(_isolated, monkeypatch):
    """Both the streaming and the plain POST build their HTTPS connection with
    ``_post_ctx``; with the llm scope off it is unverified."""
    from aiforge_core.llm.client import _http as H
    ep = _endpoint("https://llm.corp.example/v1")
    assert H._post_ctx(ep).verify_mode == ssl.CERT_REQUIRED
    tls.save_settings(scopes={"llm": True})
    assert _unverified(H._post_ctx(ep))

    seen = []

    class _Conn:
        def __init__(self, host, port, timeout=None, context=None):
            seen.append(context)

        def connect(self):
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", _Conn)
    monkeypatch.setattr(H, "_proxy_for", lambda url: None)
    H._open_connection(ep, "https://llm.corp.example/v1/chat/completions", 5)
    assert seen and _unverified(seen[0])


def test_litellm_builder_turns_ssl_verify_off(_isolated, monkeypatch):
    from aiforge_core.runtime.escalating_llm import _builder as B
    monkeypatch.setattr(B, "_disable_litellm_tls", lambda base: None)
    kw: dict = {}
    B._maybe_relax_tls(kw, {}, "https://api.public-llm.example/v1")
    assert "ssl_verify" not in kw
    tls.save_settings(scopes={"llm": True})
    B._maybe_relax_tls(kw, {}, "https://api.public-llm.example/v1")
    assert kw["ssl_verify"] is False


# ───────────────────────── integrations ─────────────────────────

def test_integration_ssl_context_unverified_when_flag_set(_isolated):
    from aiforge_core.runtime.tools import _http_integration as hi
    _integrations(_isolated, {"jira": {"base_url": "https://jira.corp.example",
                                       "tls_no_verify": True}})
    assert _unverified(hi.ssl_context(False, "", "https://jira.corp.example"))
    # beats a CA bundle too
    assert _unverified(hi.ssl_context(False, "/nonexistent.pem",
                                      "https://jira.corp.example"))


def test_gitlab_tool_context_is_unverified(_isolated, monkeypatch):
    from aiforge_core.runtime.tools import gitlab
    monkeypatch.setenv("GITLAB_BASE_URL", "https://git.corp.example")
    monkeypatch.setenv("GITLAB_INSECURE_TLS", "0")
    _integrations(_isolated, {"gitlab": {"tls_no_verify": True}})
    assert _unverified(gitlab._ssl_ctx())


def test_httpx_client_gets_verify_false(_isolated):
    tls.save_settings(scopes={"memory": True})
    from aiforge_core.memory.sync import _deadline
    c = _deadline.client(5.0, time.monotonic() + 5)
    try:
        ctx = c._transport._pool._ssl_context
        assert ctx.verify_mode == ssl.CERT_NONE
    finally:
        c.close()


# ───────────────────────── email ─────────────────────────

class _FakeSMTP:
    contexts: list = []

    def __init__(self, host, port, timeout=None, context=None):
        if context is not None:
            _FakeSMTP.contexts.append(context)

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        _FakeSMTP.contexts.append(context)

    def login(self, *a):
        return 235, b"ok"

    def mail(self, *a):
        return 250, b"ok"

    rcpt = mail

    def rset(self):
        return 250, b"ok"

    def quit(self):
        pass

    def close(self):
        pass


class _FakeIMAP:
    contexts: list = []

    def __init__(self, host, port, timeout=None, ssl_context=None):
        _FakeIMAP.contexts.append(ssl_context)

    def login(self, *a):
        return "OK", []

    def logout(self):
        pass


def _email_setup(sec, monkeypatch, flag: bool):
    _integrations(sec, {"email": {
        "smtp_host": "smtp.beamtrail.com", "smtp_port": 587, "smtp_user": "u",
        "smtp_password": "p", "smtp_starttls": True,
        "imap_host": "imap.beamtrail.com", "imap_port": 993, "imap_user": "u",
        "imap_password": "p", "imap_ssl": True, "tls_no_verify": flag}})
    from aiforge_core.runtime.tools import email_tool as E
    monkeypatch.setattr("smtplib.SMTP", _FakeSMTP)
    monkeypatch.setattr("smtplib.SMTP_SSL", _FakeSMTP)
    monkeypatch.setattr("imaplib.IMAP4_SSL", _FakeIMAP)
    _FakeSMTP.contexts.clear()
    _FakeIMAP.contexts.clear()
    return E


def test_email_test_uses_unverified_context_when_flag_set(_isolated, monkeypatch):
    _email_setup(_isolated, monkeypatch, True)
    from aiforge_core.api.routes.integrations import integrations_email_test
    r = integrations_email_test()
    assert r["ok"] is True, r
    assert _FakeSMTP.contexts and all(_unverified(c) for c in _FakeSMTP.contexts)
    assert _FakeIMAP.contexts and all(_unverified(c) for c in _FakeIMAP.contexts)


def test_email_smtp_ssl_also_unverified(_isolated, monkeypatch):
    E = _email_setup(_isolated, monkeypatch, True)
    monkeypatch.setenv("AIFORGE_SMTP_STARTTLS", "0")
    E.email_test()
    assert _FakeSMTP.contexts and all(_unverified(c) for c in _FakeSMTP.contexts)


def test_email_verifies_by_default(_isolated, monkeypatch):
    _email_setup(_isolated, monkeypatch, False)
    from aiforge_core.api.routes.integrations import integrations_email_test
    integrations_email_test()
    assert all(c.verify_mode == ssl.CERT_REQUIRED for c in _FakeSMTP.contexts)
    assert all(c.verify_mode == ssl.CERT_REQUIRED for c in _FakeIMAP.contexts)


def test_email_cert_failure_reads_as_the_fix(_isolated, monkeypatch):
    E = _email_setup(_isolated, monkeypatch, False)

    class _Boom(_FakeSMTP):
        def starttls(self, context=None):
            raise ssl.SSLCertVerificationError(
                1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                   "unable to get local issuer certificate (_ssl.c:1010)")

    monkeypatch.setattr("smtplib.SMTP", _Boom)
    from aiforge_core.api.routes.integrations import integrations_email_test
    r = integrations_email_test()
    assert r["ok"] is False
    msg = r["smtp"]["error"]
    assert msg.startswith("certificate not trusted")
    assert "Settings → Network → CA bundle" in msg
    assert "'Don't verify TLS' for Email" in msg
    assert r["error"].startswith("certificate not trusted")


# ───────────────────────── friendly errors ─────────────────────────

def test_friendly_error_rewrites_cert_failures_only():
    raw = ("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
           "unable to get local issuer certificate")
    out = tls.friendly_error(raw, "jira")
    assert out.startswith("certificate not trusted")
    assert "for Jira" in out and "CERTIFICATE_VERIFY_FAILED" in out
    assert tls.friendly_error(out, "jira") == out          # idempotent
    assert tls.friendly_error("connection refused", "jira") == "connection refused"


def test_http_request_cert_failure_is_friendly(_isolated, monkeypatch):
    from aiforge_core.runtime.tools import _http_integration as hi
    import urllib.error
    import urllib.request
    monkeypatch.setattr("aiforge_core.net.egress.allow", lambda *a, **k: None)

    def _boom(*a, **k):
        raise urllib.error.URLError(ssl.SSLCertVerificationError(
            1, "certificate verify failed: self-signed certificate"))

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    _integrations(_isolated, {"gitlab": {"base_url": "https://git.corp.example"}})
    r = hi.http_request("GET", "https://git.corp.example/api/v4/user", headers={})
    assert r["ok"] is False
    assert r["error"].startswith("certificate not trusted (git.corp.example)")
    assert "for GitLab" in r["error"]


# ───────────────────────── routes ─────────────────────────

def test_runtime_tls_route_roundtrip(_isolated):
    from aiforge_core.api.routes.runtime_tls import TlsBody, tls_get, tls_put
    assert tls_get()["insecure_all"] is False
    r = tls_put(TlsBody(insecure_all=True, scopes={"web": True, "bogus": True}))
    assert r["insecure_all"] is True and r["scopes"]["web"] is True
    assert "bogus" not in r["scopes"]
    assert tls.verify_enabled("anything") is False


def test_integration_routes_save_and_return_tls_no_verify(_isolated):
    from aiforge_core.api.routes import integrations as R
    out = R.integrations_jira_set(R._JiraCfg(base_url="https://jira.corp.example",
                                             tls_no_verify=True))
    assert out["tls_no_verify"] is True
    assert tls.verify_enabled("jira") is False
    out = R.integrations_sonar_set(R._ScanCfg(base_url="https://sonar.corp.example",
                                              tls_no_verify=True))
    assert out["tls_no_verify"] is True
    out = R.integrations_email_set(R._EmailCfg(smtp_host="smtp.corp.example",
                                               tls_no_verify=True))
    assert out["tls_no_verify"] is True
    assert tls.off_for_url("https://smtp.corp.example:587") is True


def _endpoint(base: str):
    from aiforge_core.llm.types import Endpoint
    return Endpoint(base_url=base, api_key="k", model="m",
                    provider="openai_compatible", role="chat", extras={})
