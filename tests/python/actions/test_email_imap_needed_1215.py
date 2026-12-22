"""Email with only SMTP set: Test connection passes with no warning (sending
only is a complete setup); the Actions status says why email is not configured."""
from __future__ import annotations

from aiforge_core.actions import scanner
from aiforge_core.config import integrations
from aiforge_core.runtime.tools import email_tool


def _clean_env(monkeypatch):
    for k in ("AIFORGE_IMAP_HOST", "AIFORGE_SMTP_HOST", "AIFORGE_EMAIL_DISABLE"):
        monkeypatch.delenv(k, raising=False)


def test_smtp_only_is_enough(monkeypatch):
    _clean_env(monkeypatch)
    integrations.set_("email", {"smtp_host": "smtp.beamtrail.com"})
    monkeypatch.setattr(email_tool, "_smtp_probe", lambda c: None)
    r = email_tool.email_test()
    assert r["ok"] and r["imap"] is None
    assert "warning" not in r


def test_actions_status_says_why(monkeypatch):
    _clean_env(monkeypatch)
    integrations.set_("email", {"smtp_host": "smtp.beamtrail.com"})
    st = scanner.status()["sources"]["email"]
    assert not st["configured"]
    assert st["not_configured_reason"].startswith("only SMTP")
    integrations.set_("email", {"smtp_host": "smtp.beamtrail.com",
                                "imap_host": "imap.beamtrail.com"})
    st = scanner.status()["sources"]["email"]
    assert st["configured"] and st["not_configured_reason"] == ""


def test_imap_set_no_warning(monkeypatch):
    _clean_env(monkeypatch)
    integrations.set_("email", {"smtp_host": "smtp.x.io", "imap_host": "imap.x.io"})
    monkeypatch.setattr(email_tool, "_smtp_probe", lambda c: None)
    monkeypatch.setattr(email_tool, "_imap_probe", lambda c: None)
    assert "warning" not in email_tool.email_test()


def test_imap_uses_the_smtp_login_unless_it_has_its_own(monkeypatch):
    _clean_env(monkeypatch)
    for k in ("SMTP_USER", "SMTP_PASSWORD", "IMAP_USER", "IMAP_PASSWORD", "IMAP_SSL"):
        monkeypatch.delenv(f"AIFORGE_{k}", raising=False)
    base = {"smtp_host": "h.corp.example", "smtp_user": "me", "smtp_password": "sp",
            "imap_host": "h.corp.example", "imap_ssl": True, "imap_user": "",
            "imap_password": "leftover"}

    def login(**kw):
        monkeypatch.setattr(email_tool, "_stored", lambda: {**base, **kw})
        c = email_tool._imap_conf()
        return c["user"], c["password"]
    assert login() == ("me", "sp")
    assert login(imap_user="other", imap_password="ip") == ("other", "ip")
    # never over an unencrypted connection
    assert login(imap_ssl=False)[0] == ""
