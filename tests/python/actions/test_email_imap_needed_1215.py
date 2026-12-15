"""Email with only SMTP set (12-15): Test connection passes but warns that
reading needs IMAP; the Actions status says why email is not configured."""
from __future__ import annotations

from aiforge_core.actions import scanner
from aiforge_core.config import integrations
from aiforge_core.runtime.tools import email_tool


def _clean_env(monkeypatch):
    for k in ("AIFORGE_IMAP_HOST", "AIFORGE_SMTP_HOST", "AIFORGE_EMAIL_DISABLE"):
        monkeypatch.delenv(k, raising=False)


def test_guess():
    assert email_tool.imap_host_guess("smtp.beamtrail.com") == "imap.beamtrail.com"
    assert email_tool.imap_host_guess("mail.corp.io") == "mail.corp.io"
    assert email_tool.imap_host_guess("relay.corp.io") == ""


def test_smtp_only_test_warns(monkeypatch):
    _clean_env(monkeypatch)
    integrations.set_("email", {"smtp_host": "smtp.beamtrail.com"})
    monkeypatch.setattr(email_tool, "_smtp_probe", lambda c: None)
    r = email_tool.email_test()
    assert r["ok"] and r["imap"] is None
    assert "IMAP" in r["warning"] and "imap.beamtrail.com" in r["warning"]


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
