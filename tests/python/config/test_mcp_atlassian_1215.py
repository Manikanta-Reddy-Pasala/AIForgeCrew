"""Jira & Confluence MCP (mcp-atlassian) filled from AIForge's integrations."""
from __future__ import annotations

import pytest

from aiforge_core.config import integrations, mcp_registry


@pytest.fixture(autouse=True)
def _cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CONFIG_DIR", str(tmp_path))
    for p in ("JIRA", "CONFLUENCE"):
        for k in ("BASE_URL", "TOKEN", "USER"):
            monkeypatch.delenv(f"{p}_{k}", raising=False)
    mcp_registry._COOKIE_CHECKED.clear()


def test_catalog_has_it_installable():
    e = next(c for c in mcp_registry.load_catalog() if c["id"] == "atlassian-onprem")
    assert e["installable"] and e["command"] == "uvx" and e["env"]["READ_ONLY_MODE"] == "true"


def test_env_from_integrations_pat_and_cookie():
    integrations.set_("jira", {"base_url": "https://jira.internal", "token": "PAT1",
                               "session_cookie": "JSESSIONID=abc; gw=1",
                               "tls_no_verify": True})
    integrations.set_("confluence", {"base_url": "https://wiki.internal",
                                     "token": "PAT2", "user": "mani"})
    env = mcp_registry.atlassian_env()
    assert env["JIRA_URL"] == "https://jira.internal"
    assert env["JIRA_PERSONAL_TOKEN"] == "PAT1"
    assert env["JIRA_SSL_VERIFY"] == "false"
    assert env["JIRA_CUSTOM_HEADERS"] == "Cookie=JSESSIONID=abc; gw=1"
    assert env["CONFLUENCE_USERNAME"] == "mani" and env["CONFLUENCE_API_TOKEN"] == "PAT2"
    assert "CONFLUENCE_PERSONAL_TOKEN" not in env


def test_installed_server_gets_live_env_and_keeps_its_own():
    integrations.set_("jira", {"base_url": "https://jira.internal", "token": "OLD"})
    mcp_registry.install_from_catalog("atlassian-onprem")
    integrations.set_("jira", {"token": "NEW"})           # token changed after install
    cfg = next(iter(mcp_registry.enabled_stdio_servers().values()))
    assert cfg["env"]["JIRA_PERSONAL_TOKEN"] == "NEW"
    assert cfg["env"]["READ_ONLY_MODE"] == "true"
    # the token is never stored in the registry row
    assert "NEW" not in str(mcp_registry.list_servers())


def test_nothing_configured_no_env():
    assert mcp_registry.atlassian_env() == {}
