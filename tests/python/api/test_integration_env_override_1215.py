"""Test connection names env vars that override the Settings form (12-15):
a token pasted in the UI is ignored while JIRA_TOKEN is set."""
from __future__ import annotations

import pytest

from aiforge_core.api.routes import integrations as r
from aiforge_core.config import integrations


@pytest.fixture(autouse=True)
def _own_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))


def _clear(monkeypatch):
    for p in ("JIRA", "GITLAB", "CONFLUENCE", "SONAR", "BLACKDUCK"):
        for k in ("BASE_URL", "TOKEN", "USER"):
            monkeypatch.delenv(f"{p}_{k}", raising=False)


def test_env_token_beats_pasted_token(monkeypatch):
    _clear(monkeypatch)
    integrations.set_("jira", {"base_url": "https://jira.internal",
                               "token": "NEWTOKEN-pasted-ABCD"})
    monkeypatch.setenv("JIRA_TOKEN", "OLDTOKEN-from-env-WXYZ")
    out = r._friendly({"ok": False, "error": "http 404"}, "jira")
    assert out["env_override"] == ["JIRA_TOKEN"]
    assert out["token_used"] == "…WXYZ"
    assert "NOT the one being sent" in out["hint"]
    assert "404" in out["hint"]          # the 404 explanation is kept after it


def test_no_env_just_token_tail(monkeypatch):
    _clear(monkeypatch)
    integrations.set_("gitlab", {"base_url": "https://gl.internal",
                                 "token": "glpat-123456789-QRST"})
    out = r._friendly({"ok": False, "error": "http 401"}, "gitlab")
    assert "env_override" not in out
    assert out["token_used"] == "…QRST"


def test_success_untouched(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("SONAR_TOKEN", "x" * 20)
    out = r._friendly({"ok": True}, "sonar")
    assert "token_used" not in out and "env_override" not in out
